#!/usr/bin/env python3
"""
Dragonfly Mission Control: local web GUI backend for the Insecta Tech Dragonfly 6-DOF Stewart platform.

Enforced backend safety & security invariants:
  1. CSRF / DNS-rebinding / HTTP hardening: per-boot X-Dragonfly-Token (with fail-safe local-only bypass ONLY for
     E-STOP / Park when Host + Origin + application/json pass), static allowlist, Transfer-Encoding rejection,
     64 KB cap, socket timeouts on every connection, strict RFC 8259 JSON.
  2. Strict finite-number & IPv4 validation: rejects NaN/Infinity/booleans/control chars everywhere, and validates UDP
     IPs with ipaddress.IPv4Address (zero DNS stalls).
  3. Two epochs, checked inside `_io_lock` before every write: `_tx_epoch` (any stop, disarm, park, switch) drops
     trailing A frames, `_stop_epoch` (E-STOP only) drops everything an E-STOP overtook, state writes included.
  4. Rig height is tracked per board in `down_at` and starts unknown. Only a link proven to reach a board may start that
     board's P 2 descent timer. Lift, travel changes, calibration and bench moves wait until all three are down.
  5. Console, tactile and FlyPT text never reaches the wire: it is parsed, and a canonical line is rebuilt from the values.
  6. FlyPT View-Only mode touches only `proxy_preview_axes_u16`. Live forwarding is the single writer while it is on.
  7. Re-arming or leaving Detached Bench Mode while lifted holds the current output instead of snapping to a stale pose.
  8. UDP uses native USR-TCP232-T2 UART4 framing (atomic `G 0 100 ...` + `P3`, atomic 6-line `A 1..6`, `A -> 20 ms -> P0`
     unlatch) pinned to one NIC via macOS IP_BOUND_IF.
  9. Fibre calibration needs Detached Bench Mode, a rig that is down, and an IDLE sibling axis. E-STOP and the dead-man
     watchdog abort it and command that axis to IDLE.
"""

from __future__ import annotations

import argparse
import glob
import ipaddress
import json
import math
import os
import queue
import re
import secrets
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gui.kinematics import (  # noqa: E402
    BASE_WORLD,
    POSE_LIMITS,
    axes_to_lengths,
    compute_fk,
    compute_ik,
    finite_float as _finite_float,
)

GUI_DIR = Path(__file__).resolve().parent
LEGACY_PY = Path.home() / ".cache/insecta/odrive04-venv/bin/python3.11"

STATIC_ALLOWLIST = {"index.html", "app.js", "styles.css"}
READONLY_QUERY_ALLOWLIST = {"c8", "C 8 0", "C 8 1", "C 7 0", "C 7 1"}
EXPECTED_BOARD_SERIALS = {
    "12": 0x0000205135853056,
    "34": 0x0000207C35853056,
    "56": 0x0000207835843056,
}
BOARD_BY_SERIAL = {
    EXPECTED_BOARD_SERIALS["12"]: 120,
    EXPECTED_BOARD_SERIALS["34"]: 121,
    EXPECTED_BOARD_SERIALS["56"]: 122,
}
ALL_BOARDS = frozenset(BOARD_BY_SERIAL.values())

SESSION_TOKEN = secrets.token_urlsafe(32)

LIFT_SETTLE_S = 10.0  # Firmware P 3 takes 8.03 s (40% travel) to 8.94 s (100% travel)
LIFT_CRAWL_S = 40.0  # The same 70,000 counts while P 1 still has vel_limit crushed to ~1980 counts/s
PARK_DESCENT_S = 11.5  # P 2 from 140,000 counts takes ~11.2 s
PARK_CRAWL_S = 80.0  # The same descent with a crushed vel_limit
P1_DECAY_S = 0.065  # P 1 keeps multiplying vel_limit by 0.99 for 57.6 ms, over any G sent meanwhile
LATCH_GAP_S = 0.12  # firmware latches hold_zero after 150 ms without an A frame
PROXY_HOLD_AFTER_S = 0.08  # FlyPT silence before keepalives start; longer than one frame at 15 Hz
PROXY_HOLD_POLL_S = 0.02
RX_POLL_S = 0.015  # Longest wait that cannot notice an E-STOP
REPLY_WAIT_S = 0.30
REPLY_COALESCE_S = 0.020  # Three boards answer one broadcast query
CDC_WRITE_TIMEOUT_S = 0.25
SSE_WRITE_TIMEOUT_S = 5.0
MAX_POST_BYTES = 65536
MAX_CAL_LOG_LINES = 200
MAX_BUMP = 4.0

Target = int | tuple[str, int]  # A drive_id, or ("cdc", session_id) for a USB board that c8 has not identified yet


class CriticalStopFailure(RuntimeError):
    """A stop, Park or disarm may not have reached the rig. The GUI raises its AC-cutoff alarm on this."""


class BodyTooLarge(ValueError):
    pass


# ---------------------------------------------------------------------------
# Strict Validation Helpers
# ---------------------------------------------------------------------------

def _reject_nonfinite(val: str) -> Any:
    raise ValueError(f"Non-finite JSON constant rejected: {val}")


def _finite_or_none(obj: Any) -> Any:
    """Replace every NaN/Infinity in decoded data with None so it always serializes as strict JSON."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _finite_or_none(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_finite_or_none(v) for v in obj]
    return obj


def _finite_int(val: Any, lo: int, hi: int, name: str = "value") -> int:
    return int(round(_finite_float(val, lo, hi, name)))


def _strict_bool(body: dict[str, Any], key: str) -> bool:
    val = body.get(key, False)
    if not isinstance(val, bool):
        raise ValueError(f"{key} must be a boolean")
    return val


def _validate_ascii_line(cmd: str) -> str:
    clean = cmd.strip()
    if not clean:
        raise ValueError("Empty command")
    if any(ord(c) < 32 or ord(c) > 126 for c in clean):
        raise ValueError("Command contains forbidden control or non-ASCII characters")
    if "!" in clean:
        raise ValueError("Command contains '!', which the firmware reads as end of line (0x080219ee)")
    if len(clean) > 200:
        raise ValueError("Command too long")
    return clean


def _validate_ipv4(ip_str: str, name: str) -> str:
    s = ip_str.strip()
    try:
        return str(ipaddress.IPv4Address(s))
    except ipaddress.AddressValueError as exc:
        raise ValueError(f"Invalid IPv4 address for {name}: {ip_str!r}") from exc


def _hardware_forbidden() -> bool:
    return os.environ.get("INSECTA_NO_HARDWARE") == "1"


def _refuse_real_fibre() -> None:
    """Fibre jobs run odrive.find_any() on real USB. A fake interpreter under the temp dir stays allowed for tests."""
    if _hardware_forbidden() and not LEGACY_PY.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise PermissionError("INSECTA_NO_HARDWARE=1 forbids Fibre access to a real ODrive")


_WIRE_EOL = re.compile(r"[!\r\n]+")


def split_wire_lines(text: str) -> list[str]:
    """
    Split text into the lines the firmware would run: CR, LF and '!' end a line, ';' starts a comment, and '*<xor>' is a
    decimal checksum. Lines with a wrong checksum are dropped, as the firmware does.
    """
    lines: list[str] = []
    for raw in _WIRE_EOL.split(text):
        body, star, checksum = raw.partition(";")[0].partition("*")
        if star:
            xor = 0
            for ch in body:
                xor ^= ord(ch)
            sent = re.match(r"\s*(\d+)", checksum)
            if sent is None or int(sent[1]) != xor:
                continue
        if body.strip():
            lines.append(body.strip())
    return lines


def _wire_int(tok: str, lo: int, hi: int, name: str) -> int:
    if not re.fullmatch(r"\d{1,6}", tok) or not lo <= int(tok) <= hi:
        raise ValueError(f"{name} must be a whole number from {lo} to {hi}, got {tok!r}")
    return int(tok)


TUNING_RANGES = {
    "vel_limit": (10, 100),
    "accel": (10, 100),
    "gain": (10, 100),
    "response": (10, 100),
    "rpm_gain": (0, 100),
    "travel": (20, 100),
}


def parse_console_tuning(line: str) -> dict[str, int]:
    """Parse 'G 0 100 <accel> <gain> <response> <rpm_gain> <travel>'."""
    toks = line.split()
    if len(toks) != 8 or toks[:2] != ["G", "0"]:
        raise ValueError("Expected: G 0 100 <accel> <gain> <response> <rpm_gain> <travel>")
    if toks[2] != "100":
        raise ValueError("G needs vel_limit 100: lower values run faster (0x0802068a vdiv bug)")
    return {k: _wire_int(tok, *TUNING_RANGES[k], k) for k, tok in zip(TUNING_RANGES, toks[2:])}


def validate_tactile(raw: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    if "rpm" in raw:
        clean["rpm"] = _finite_int(raw["rpm"], 0, 18000, "rpm")
    if "throttle" in raw:
        clean["throttle"] = _finite_float(raw["throttle"], 0.0, 1.0, "throttle")
    if "bumps" in raw:
        bumps = raw["bumps"]
        if not isinstance(bumps, list) or len(bumps) != 4:
            raise ValueError("bumps must be a list of exactly 4 numbers")
        clean["bumps"] = [_finite_float(x, -MAX_BUMP, MAX_BUMP, f"bump[{i}]") for i, x in enumerate(bumps)]
    return clean


def tactile_lines(tactile: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    if "rpm" in tactile:
        lines.append(f"T 48 {tactile['rpm']} 0 0 0")
    if "throttle" in tactile:
        lines.append(f"E2 {tactile['throttle']:.3f}")
    if "bumps" in tactile:
        lines.append("T 100 " + " ".join(f"{b:.3f}" for b in tactile["bumps"]))
    return lines


def parse_console_tactile(line: str) -> dict[str, Any]:
    """Parse 'T 48 <rpm>', 'E2 <throttle>' or 'T 100 <b0> <b1> <b2> <b3>'."""
    toks = line.split()
    if toks[:2] == ["T", "48"] and (len(toks) == 3 or (len(toks) == 6 and all(re.fullmatch(r"0(\.0*)?", t) for t in toks[3:]))):
        return validate_tactile({"rpm": toks[2]})
    if toks[0] == "E2" and len(toks) == 2:
        return validate_tactile({"throttle": toks[1]})
    if toks[:2] == ["T", "100"] and len(toks) == 6:
        return validate_tactile({"bumps": toks[2:]})
    raise ValueError("Expected: T 48 <rpm>, E2 <throttle> or T 100 <b0> <b1> <b2> <b3>")


def validate_bench_move(motor: Any, pos: Any, speed: Any) -> str:
    if isinstance(motor, bool):
        raise ValueError(f"motor must be 0 or 1, got {motor!r}")
    try:
        if isinstance(motor, (int, str)):
            axis = int(motor)
        elif isinstance(motor, float) and motor.is_integer():
            axis = int(motor)
        else:
            axis = -1
    except ValueError:
        axis = -1
    if axis not in (0, 1):
        raise ValueError(f"motor must be 0 or 1, got {motor!r}")
    return f"x {axis} {_finite_float(pos, 0.0, 40000.0, 'pos'):.1f} {_finite_float(speed, 100.0, 3000.0, 'speed'):.1f}"


@dataclass
class ProxyPacket:
    axes: list[float] | None = None
    gains: dict[str, int] = field(default_factory=dict)
    park: bool = False
    lift: bool = False


def _decode_a_lines(rows: list[list[str]]) -> tuple[list[float] | None, dict[str, int]]:
    """Read a FlyPT 14-argument A line (the last one wins) or a native batch of A 1..6 lines."""
    wide = [row for row in rows if len(row) >= 7]
    if wide:
        row = wide[-1]
        axes = [_finite_float(tok, 0.0, 65535.0, f"A{i}") for i, tok in enumerate(row[1:7], start=1)]
        for tok, name in zip(row[7:9], ("rpm", "acc")):
            _finite_float(tok, 0.0, 65535.0, name)
        return axes, {k: _finite_int(tok, *TUNING_RANGES[k], k) for k, tok in zip(TUNING_RANGES, row[9:14])}
    by_axis = {_wire_int(row[1], 1, 6, "axis"): _finite_float(row[2], 0.0, 65535.0, "A") for row in rows if len(row) == 3}
    return ([by_axis[i] for i in range(1, 7)] if len(by_axis) == 6 else None), {}


def decode_proxy_packet(text: str) -> ProxyPacket:
    """Decode one FlyPT datagram. Remote G and P 0 lines are ignored: this server builds its own."""
    lines = split_wire_lines(text)
    packet = ProxyPacket(
        park=any(re.match(r"P\s*0*2(?!\d)", ln, re.I) for ln in lines),
        lift=any(re.match(r"P\s*0*3(?!\d)", ln, re.I) for ln in lines),
    )
    try:
        packet.axes, packet.gains = _decode_a_lines([ln.split() for ln in lines if ln.startswith("A ")])
    except ValueError:
        packet.axes = None
    return packet


# ---------------------------------------------------------------------------
# Protocol Parsers (Insecta 0.4.8-dev D1 T999 / T1000 / T1001 / T1010)
# ---------------------------------------------------------------------------

DRIVE_ID_DECODE = {0: 120, 1: 121, 2: 122, 3: 1, 4: 2, 5: 3, 6: 4, 7: 5, 8: 6}

# T1001 field -> expected value on this Dragonfly rig (drive_id checked separately).
EXPECTED_CONFIG = {
    "pole_pairs": 4,
    "cpr": 4096,
    "use_index": 1,
    "ov_trip_v": 25,
    "pitch_mm": 15,
    "current_peak_a": 70,
    "encoder_pre_calibrated": 1,
    "motor_pre_calibrated": 1,
    "stroke_mm": 600,
}


def _wire_float(tok: str, digits: int) -> float | None:
    val = float(tok)
    return round(val, digits) if math.isfinite(val) else None


def _parse_serial(parts: list[str]) -> dict[str, Any] | None:
    sn = int(parts[3].split(".", 1)[0])
    return {"type": "serial", "serial_dec": sn, "serial_hex": f"0x{sn:016x}"} if sn >= 0 else None


def _parse_config_dump(parts: list[str]) -> dict[str, Any]:
    vals = parts[3:17]
    did_idx = int(vals[12])
    did = DRIVE_ID_DECODE.get(did_idx, did_idx)
    cfg: dict[str, Any] = {
        "type": "config_dump",
        "pole_pairs": int(vals[0]),
        "cpr": int(vals[1]),
        "use_index": int(vals[2]),
        "duty_cycle_time_s": int(vals[3]),
        "ov_trip_v": int(vals[4]),
        "pitch_mm": int(vals[5]),
        "current_peak_a": int(vals[6]),
        "current_lim_tolerance": _wire_float(vals[7], 4),
        "dead_current_a": int(vals[8]),
        "dead_lift_counts": int(vals[9]),
        "encoder_pre_calibrated": int(vals[10]),
        "motor_pre_calibrated": int(vals[11]),
        "drive_id_idx": did_idx,
        "drive_id": did,
        "stroke_mm": int(vals[13]),
    }
    warnings = [f"{k}={cfg[k]} (expected {want})" for k, want in EXPECTED_CONFIG.items() if cfg[k] != want]
    if did not in ALL_BOARDS:
        warnings.append(f"drive_id={did} (expected 120/121/122)")
    return {**cfg, "warnings": warnings}


def _parse_status(parts: list[str]) -> dict[str, Any]:
    fields = (("vbus_v", 2), ("ibus_total_a", 2), ("iq_a", 2), ("inv_temp_c", 1), ("pos_est", 1), ("vel_est", 1))
    values = {name: _wire_float(tok, digits) for (name, digits), tok in zip(fields, parts[4:10])}
    return {"type": "status", "axis": int(parts[3]), **values}


def _parse_move_echo(parts: list[str]) -> dict[str, Any]:
    return {"type": "move_echo", "axis": parts[3], "pos": parts[4], "vel": parts[5]}


REPLY_PARSERS: dict[str, tuple[int, Callable[[list[str]], dict[str, Any] | None]]] = {
    "T999": (4, _parse_serial),
    "T1000": (10, _parse_status),
    "T1001": (17, _parse_config_dump),
    "T1010": (6, _parse_move_echo),
}


def parse_insecta_reply(line: str) -> dict[str, Any] | None:
    line = line.strip()
    parts = line.split()
    if len(parts) < 4 or parts[0] != "D1":
        return None
    min_parts, parser = REPLY_PARSERS.get(parts[1], (0, None))
    if parser is None or len(parts) < min_parts:
        return {"type": "raw", "line": line}
    try:
        return parser(parts)
    except (ValueError, OverflowError):
        return None


@dataclass
class LinkSession:
    session_id: int
    transport: str  # sim | udp | cdc
    target_ip: str = ""
    nic_network: ipaddress.IPv4Network | None = None
    c8_sent: bool = False
    verified_boards: set[int] = field(default_factory=set)
    reply_source_ip: str | None = None
    source_conflict: bool = False
    conflict_logged: bool = False
    query_axis: str | None = None  # Axis of the last C 7 / C 8, which T1001 replies do not repeat
    rx_tail: bytes = b""

    @property
    def cdc_token(self) -> tuple[str, int]:
        return ("cdc", self.session_id)

    def targets(self) -> set[Target]:
        """Every board a frame on this link reaches."""
        if self.transport == "udp":
            return set(ALL_BOARDS)
        if self.transport == "cdc":
            return set(self.verified_boards) or {self.cdc_token}
        return set()

    def _is_broadcast(self) -> bool:
        limited = ipaddress.IPv4Address(self.target_ip)
        return str(limited) == "255.255.255.255" or (
            self.nic_network is not None and limited == self.nic_network.broadcast_address
        )

    def trusts_source(self, ip: str) -> bool:
        """True when a UDP reply comes from the bridge: the target itself, or one consistent host on the bound subnet."""
        if not self._is_broadcast():
            return ip == self.target_ip
        if self.nic_network is None or ipaddress.IPv4Address(ip) not in self.nic_network:
            return False
        if self.reply_source_ip is None:
            self.reply_source_ip = ip
        if ip != self.reply_source_ip:
            self.source_conflict = True
        return not self.source_conflict


@dataclass
class NewLink:
    """Validated settings plus the handle already opened for them."""

    mode: str
    udp_ip: str
    udp_port: int
    udp_bind: str
    cdc_port: str
    nic_network: ipaddress.IPv4Network | None = None
    sock: socket.socket | None = None
    cdc_fd: int | None = None
    cdc_close: Callable[[], None] | None = None

    def label(self) -> str:
        if self.mode == "udp":
            return f"UDP {self.udp_ip}:{self.udp_port} via {self.udp_bind}"
        return f"USB {self.cdc_port}" if self.mode == "cdc" else "simulation"

    def close(self) -> None:
        for closer in (self.sock.close if self.sock else None, self.cdc_close):
            _close_quietly(closer)


@dataclass
class ProxyRun:
    sock: socket.socket
    allow_source_ip: str | None
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None


def _close_quietly(closer: Callable[[], None] | None) -> None:
    if closer is None:
        return
    try:
        closer()
    except OSError:
        pass


def _stop_process(proc: subprocess.Popen | None, timeout: float) -> None:
    if proc is None or proc.poll() is not None:
        return
    for stop in (proc.terminate, proc.kill):
        try:
            stop()
            proc.wait(timeout=timeout)
            return
        except (OSError, subprocess.TimeoutExpired):
            continue


def _wave_pose(mode: str, s: float, c: float, amp: float) -> dict[str, float]:
    moves = {
        "heave_sine": {"heave": s * 70.0},
        "roll_rock": {"roll": s * 8.0},
        "pitch_nod": {"pitch": s * 8.0},
        "circle_orbit": {"surge": c * 50.0, "sway": s * 50.0, "roll": s * 5.0, "pitch": c * 5.0},
    }
    return {k: moves[mode].get(k, 0.0) * amp for k in POSE_LIMITS}


WAVE_MODES = {"off", "heave_sine", "roll_rock", "pitch_nod", "circle_orbit", "axis_sweep"}


def _sse_event(snapshot: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(snapshot, allow_nan=False)}\n\n".encode("utf-8")


def _fibre_env() -> dict[str, str]:
    return {**os.environ, "DYLD_LIBRARY_PATH": "/opt/homebrew/lib"}


def _popen_fibre(script: str) -> subprocess.Popen:
    _refuse_real_fibre()
    return subprocess.Popen([str(LEGACY_PY), "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, env=_fibre_env())


def _spin_script(board: str, axis: str) -> str:
    exp_sn = EXPECTED_BOARD_SERIALS[board]
    return (
        "import json, sys, time, odrive\n"
        f"odrv = odrive.find_any(serial_number='{exp_sn:012X}', timeout=25)\n"
        f"assert odrv.serial_number == {exp_sn}, f'Wrong board: {{hex(odrv.serial_number)}}'\n"
        f"ax = getattr(odrv, {axis!r})\n"
        "cpr = float(ax.encoder.config.cpr)\n"
        "start_cnt = ax.encoder.shadow_count\n"
        "while True:\n"
        "    cnt = ax.encoder.shadow_count\n"
        "    d = {'status':'live','serial':hex(odrv.serial_number),'vbus':round(odrv.vbus_voltage,2),\n"
        "         'state':ax.current_state,'err':hex(ax.error),'enc_err':hex(ax.encoder.error),\n"
        "         'shadow_count':cnt,'delta_counts':cnt-start_cnt,'revs':round((cnt-start_cnt)/cpr,3),\n"
        "         'pos_estimate':round(ax.encoder.pos_estimate,1),'vel_estimate':round(ax.encoder.vel_estimate,1),\n"
        "         'index_found':bool(ax.encoder.index_found),'is_ready':bool(ax.encoder.is_ready),'cpr':int(cpr)}\n"
        "    print(json.dumps(d, allow_nan=False), flush=True)\n"
        "    time.sleep(0.1)\n"
    )


def _calibration_script(board: str, axis: str, enable_startup: bool) -> str:
    exp_sn = EXPECTED_BOARD_SERIALS[board]
    sibling_axis = "axis0" if axis == "axis1" else "axis1"
    return f"""
import json, time, odrive
print("Connecting to Board {board} ({exp_sn:#014x}) over USB Fibre v0.1...", flush=True)
odrv = odrive.find_any(serial_number="{exp_sn:012X}", timeout=30)
assert odrv.serial_number == {exp_sn}, f"Wrong board connected: {{hex(odrv.serial_number)}}"
ax = getattr(odrv, {axis!r})
sib = getattr(odrv, {sibling_axis!r})
print(f"Connected {{hex(odrv.serial_number)}} vbus={{odrv.vbus_voltage:.2f}}V (sibling state={{sib.current_state}})", flush=True)
if sib.current_state != 1:
    raise RuntimeError(f"Sibling {sibling_axis} is not IDLE (state={{sib.current_state}}) — refusing to start calibration while loaded!")
try:
    ax.requested_state = 1
    ax.error = ax.motor.error = ax.encoder.error = 0
    ax.motor.config.pre_calibrated = False
    ax.encoder.config.pre_calibrated = False
    time.sleep(0.2)
    print("Requesting AXIS_STATE_FULL_CALIBRATION_SEQUENCE (state 3)...", flush=True)
    ax.requested_state = 3
    deadline = time.monotonic() + 30.0
    finished = False
    while time.monotonic() < deadline:
        time.sleep(0.3)
        if ax.current_state == 1:
            finished = True
            break
    if not finished:
        ax.requested_state = 1
        raise RuntimeError("Calibration timed out after 30s — forced IDLE!")
    print(f"Calibration finished: state={{ax.current_state}} err={{hex(ax.error)}} m_err={{hex(ax.motor.error)}} e_err={{hex(ax.encoder.error)}}", flush=True)
    if ax.error != 0 or not ax.motor.is_calibrated or not ax.encoder.is_ready:
        raise RuntimeError(f"Calibration failed: err={{hex(ax.error)}} m={{hex(ax.motor.error)}} e={{hex(ax.encoder.error)}}")
    r_val = ax.motor.config.phase_resistance
    l_uh = ax.motor.config.phase_inductance * 1e6
    off = ax.encoder.config.offset
    pp = ax.motor.config.pole_pairs
    cpr = ax.encoder.config.cpr
    use_idx = bool(ax.encoder.config.use_index)
    trav = getattr(ax.controller.config, "trav_upper_lim", 140000)
    print(f"Measured R={{r_val:.5f}} Ohm, L={{l_uh:.2f}} uH, offset={{off}}, pp={{pp}}, cpr={{cpr}}, idx={{use_idx}}, trav={{trav}}", flush=True)
    if not (0.015 <= r_val <= 0.080 and 40.0 <= l_uh <= 160.0):
        raise RuntimeError("Measured R/L out of sane Dragonfly bounds (expected ~0.031 Ohm / ~89 uH) — refusing to save!")
    if pp != 4 or cpr != 4096 or not use_idx or abs(trav - 140000) > 1000:
        raise RuntimeError(f"Board config mismatch (pp={{pp}}, cpr={{cpr}}, idx={{use_idx}}, trav={{trav}}) — fix NVM config before saving!")
    if sib.current_state != 1:
        raise RuntimeError(f"Sibling {sibling_axis} is not IDLE (state={{sib.current_state}}) — refusing to save_configuration()/reboot() while loaded!")
    ax.motor.config.pre_calibrated = True
    ax.encoder.config.pre_calibrated = True
    if {bool(enable_startup)}:
        ax.config.startup_motor_calibration = False
        ax.config.startup_encoder_offset_calibration = False
        ax.config.startup_encoder_index_search = True
        ax.config.startup_closed_loop_control = True
        ax.config.startup_sensorless_control = False
        print("Enabled startup_encoder_index_search + startup_closed_loop_control.", flush=True)
    else:
        # Explicitly clear ALL startup flags so an already-configured board boots safely in IDLE!
        ax.config.startup_motor_calibration = False
        ax.config.startup_encoder_offset_calibration = False
        ax.config.startup_encoder_index_search = False
        ax.config.startup_closed_loop_control = False
        ax.config.startup_sensorless_control = False
        assert not ax.config.startup_closed_loop_control and not ax.config.startup_encoder_index_search
        print("Cleared startup_* = False (verified safe idle boot) until you inspect R/L/offset.", flush=True)
    ax.requested_state = 1
    time.sleep(0.2)
    print("Saving configuration to NVM...", flush=True)
    odrv.save_configuration()
    time.sleep(2.5)
    print("Rebooting board...", flush=True)
    try:
        odrv.reboot()
    except Exception as exc:
        print(f"USB link dropped by the reboot, as expected ({{type(exc).__name__}})", flush=True)
    print("RESULT:" + json.dumps({{
        "ok": True,
        "R": r_val,
        "L_uH": l_uh,
        "offset": off,
        "startup_enabled": {bool(enable_startup)},
    }}, allow_nan=False), flush=True)
except Exception:
    try:
        ax.requested_state = 1
    except Exception as exc:
        print(f"COULD NOT COMMAND IDLE, cut AC power: {{exc}}", flush=True)
    raise
"""


class RigController:
    """
    Owns the link, the power state and what is known about the rig's height.

    Commands run one at a time under _command_lock. Only E-STOP cuts in: it bumps _stop_epoch and drops to ESTOPPED under
    self.lock, which cancels the running command's remaining frames and state writes, then sends without waiting for it.

    Lock order: _command_lock -> _estop_tx_lock -> _a_tx_lock -> _io_lock -> self.lock -> _proc_lock. None is held across
    a socket bind, a thread join or a wait for readiness.

    clock and sleep are replaceable for simulated time. Reply waits and thread wakeups always use real time.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 serial_factory: Callable[[str], Any] | None = None, allow_test_cdc: bool = False) -> None:
        self._clock = clock
        self._sleep = sleep
        self._serial_factory = serial_factory
        self._allow_test_cdc = allow_test_cdc

        self.lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._a_tx_lock = threading.RLock()
        self._estop_tx_lock = threading.Lock()
        self._command_lock = threading.Lock()
        self._proc_lock = threading.Lock()

        self.transport = "sim"  # sim | udp | cdc
        self.armed = False
        self.detached_bench_mode = False
        self.max_slew_u16_per_sec = 10000.0
        self._tx_epoch = 0  # Bumped on every stop/disarm/park/switch; drops trailing A frames
        self._stop_epoch = 0  # Bumped on E-STOP only; drops whatever the E-STOP overtook
        self._estops_running = 0
        self._estop_done: tuple[int, int] | None = None  # (_stop_epoch when stop frames last went out, how many)

        self.udp_target_ip = "255.255.255.255"
        self.udp_port = 20108
        self.udp_bind_ip = "0.0.0.0"
        self.cdc_port = ""
        self.cdc_fd: int | None = None
        self._cdc_close: Callable[[], None] | None = None
        self.udp_sock: socket.socket | None = None
        self._last_session_id = 0
        self._link_labels: dict[int, str] = {}
        self.link = self._new_session("sim", "simulation")

        self.power_state = "PARKED"  # PARKED | PARKING | LIFTING | LIFTED | PAUSED | ESTOPPED
        self.lift_ready_at = 0.0

        # Physical height, per board. Simulation never touches any of this, and it outlives transport switches.
        self.startup_park_assumed = True  # Nobody has confirmed yet that the rig is down
        self.down_at: dict[Target, float] = dict.fromkeys(ALL_BOARDS, math.inf)  # inf = raised or unknown
        self.crushed_by: dict[Target, set[int]] = {b: {0} for b in ALL_BOARDS}  # Session 0 = possible pre-restart crush
        self.lifted_by: dict[Target, int | None] = dict.fromkeys(ALL_BOARDS)
        self._descent_s = PARK_DESCENT_S
        self._stopped_at_u16 = [32767] * 6
        self._last_p1_at = -math.inf

        self._last_a_tx_ts = 0.0
        self._last_slew_ts = 0.0
        self._unlatch_pending = False
        self._bench_move_until = 0.0
        self.pose = dict.fromkeys(POSE_LIMITS, 0.0)
        self.axis_override = False
        self.target_axes_u16 = [32767] * 6
        self.output_axes_u16 = [32767.0] * 6
        # Firmware 0x0802068a vdiv.f32 bug: vel_limit=100 is slowest/nominal (204,800 counts/s); <100 runs FASTER!
        # Travel=100 matches boot P3 lift height (70,000 counts) so first A-frame has zero vertical step drop.
        self.tuning = {
            "vel_limit": 100,
            "accel": 40,
            "gain": 50,
            "response": 50,
            "rpm_gain": 0,
            "travel": 100,
        }
        self.tactile: dict[str, Any] = {"rpm": 0, "throttle": 0.0, "bumps": [0.0, 0.0, 0.0, 0.0]}
        self.stream_hz = 20.0
        self.streaming = False

        self.wave = {"mode": "off", "amplitude": 0.30, "freq_hz": 0.30, "t0": 0.0, "phase": 0.0}
        self.wire_log: list[dict[str, Any]] = []
        self.last_parsed: dict[str, Any] = {"boards": {}}
        self._fk_last: tuple[tuple[float, ...], dict[str, Any]] | None = None

        # FlyPT Mover UDP proxy (View-Only preview is strictly isolated from live targets!)
        self.proxy_running = False
        self.proxy_listen_port = 20109
        self.proxy_bind_host = "127.0.0.1"
        self.proxy_allow_source_ip: str | None = None
        self.proxy_forward = False
        self.proxy_scale = 0.5
        self.proxy_packets = 0
        self.proxy_dropped = 0
        self.proxy_last_frame = ""
        self.proxy_preview_axes_u16: list[int] | None = None
        self._reserved_proxy_port: int | None = None
        self._proxy_run: ProxyRun | None = None
        self._proxy_gen = 0

        # Fibre v0.1 Hand-Spin Monitor & Calibration Subprocesses
        self.spin_running = False
        self.spin_board = "56"
        self.spin_axis = "axis1"
        self.spin_data: dict[str, Any] = {}
        self._spin_proc: subprocess.Popen | None = None

        self._cal_proc: subprocess.Popen | None = None
        self._cal_board: str | None = None
        self._cal_axis: str | None = None
        self._cal_gen = 0
        self.cal_status: dict[str, Any] = {"running": False, "log": [], "result": None}

        # SSE subscribers & active client heartbeat dead-man watchdog
        self.subscribers: list[queue.Queue] = []
        self._last_heartbeat = self._clock()

        self._stop_event = threading.Event()
        self._worker = threading.Thread(target=self._loop, daemon=True)
        self._worker.start()

    # -- Per-Board Height & vel_limit Tracking (Always call under self.lock) --

    @property
    def live_rig_down_at(self) -> float:
        """When the last board is known to be down: inf = raised or unknown, future = P 2 descent running."""
        return max(self.down_at.values(), default=0.0)

    @property
    def live_rig_down(self) -> bool:
        return self._clock() >= self.live_rig_down_at

    def rig_raised(self) -> bool:
        """False only once every board is known to be down. The first time that happens settles the startup doubt."""
        if not self.live_rig_down:
            return True
        self.startup_park_assumed = False
        self.down_at = {b: self.down_at.get(b, 0.0) for b in ALL_BOARDS}
        self.lifted_by = {b: self.lifted_by.get(b) for b in ALL_BOARDS}
        return False

    def _is_proven_for(self, link: LinkSession, target: Target) -> bool:
        """True when a P 2 on this link is known to reach that board."""
        if isinstance(target, tuple):
            return target == link.cdc_token or ALL_BOARDS <= link.verified_boards
        return target in link.verified_boards or self.lifted_by.get(target) == link.session_id

    def _mark_lifting_locked(self, link: LinkSession) -> None:
        now = self._clock()
        for t in link.targets():
            if now >= self.down_at.get(t, self.live_rig_down_at) or t in link.verified_boards:
                self.lifted_by[t] = link.session_id
        self.down_at.update(dict.fromkeys(link.targets(), math.inf))

    def _start_descent_locked(self, link: LinkSession) -> None:
        now = self._clock()
        self._descent_s = PARK_CRAWL_S if self.crushed_by else PARK_DESCENT_S
        for t, d in self.down_at.items():
            if now < d and self._is_proven_for(link, t):
                self.down_at[t] = now + self._descent_s

    def _forget_descents_locked(self) -> None:
        """A stop froze the rig somewhere: every board that was not down yet is at an unknown height again."""
        now = self._clock()
        for t, d in self.down_at.items():
            if now < d:
                self.down_at[t] = math.inf

    def _mark_crushed_locked(self) -> None:
        for t in self.link.targets():
            self.crushed_by.setdefault(t, set()).add(self.link.session_id)

    def _mark_p1_locked(self) -> None:
        self._mark_crushed_locked()
        self._forget_descents_locked()
        self._last_p1_at = self._clock()

    def _clear_crush(self, link: LinkSession, epoch: int) -> None:
        """G went out on this link: forget the crushes it is known to have undone."""
        with self.lock:
            if self._stop_epoch != epoch or self.link is not link or self._clock() < self._last_p1_at + P1_DECAY_S:
                return
            kept: dict[Target, set[int]] = {}
            for t, sessions in self.crushed_by.items():
                verified = ALL_BOARDS <= link.verified_boards if isinstance(t, tuple) else t in link.verified_boards
                left = set() if verified else sessions - {link.session_id}
                if left:
                    kept[t] = left
            self.crushed_by = kept

    def _note_board_serial(self, link: LinkSession, serial: int, source_ip: str | None) -> bool:
        """A c8 reply proves which board this link reaches. Ignores replies nobody asked for or a stranger sent."""
        board = BOARD_BY_SERIAL.get(serial)
        if board is None or not link.c8_sent:
            return False
        if link.transport == "udp" and not (source_ip and link.trusts_source(source_ip)):
            if link.source_conflict:
                self._distrust_link_locked(link)
            return False
        if link.transport == "cdc":
            if link.verified_boards - {board}:
                return False
            self._adopt_cdc_board_locked(link, board)
        link.verified_boards.add(board)
        return True

    def _distrust_link_locked(self, link: LinkSession) -> None:
        """Two hosts answered one broadcast c8, so none of the replies on this link prove anything."""
        now = self._clock()
        for t in link.verified_boards:
            if now < self.down_at[t] and self.lifted_by.get(t) != link.session_id:
                self.down_at[t] = math.inf
        link.verified_boards.clear()
        if not link.conflict_logged:
            link.conflict_logged = True
            self.log_wire("ERR", "c8 replies came from more than one IP. No board counts as verified on this link.")

    def _adopt_cdc_board_locked(self, link: LinkSession, board: int) -> None:
        """Move what was recorded for the unidentified USB board over to its real drive_id."""
        sessions = self.crushed_by.pop(link.cdc_token, None)
        if sessions:
            self.crushed_by.setdefault(board, set()).update(sessions)
        self.down_at[board] = max(self.down_at[board], self.down_at.pop(link.cdc_token, 0.0))
        lifter = self.lifted_by.pop(link.cdc_token, None)
        if lifter is not None:
            self.lifted_by[board] = lifter

    def _grounded_state_locked(self) -> str:
        if not self.rig_raised():
            return "PARKED"
        return "PARKING" if math.isfinite(self.live_rig_down_at) else "ESTOPPED"

    # -- Safety Interlock Helpers (Always call under self.lock) --

    def require_motion_armed(self, action_name: str) -> None:
        if self.transport != "sim" and not self.armed:
            raise PermissionError(
                f"Blocked '{action_name}': Hardware is DISARMED. Click ARM HARDWARE before commanding motion."
            )

    def require_bench_mode_if_hw(self, action_name: str) -> None:
        if self.transport != "sim":
            self.require_motion_armed(action_name)
            if not self.detached_bench_mode:
                raise PermissionError(
                    f"Blocked '{action_name}': Single-axis/bench commands can rack or bend an assembled hexapod. "
                    "Enable 'Detached Bench Mode' only when testing a mechanically disconnected actuator."
                )

    def _require_rig_down(self, action_name: str) -> None:
        if not self.rig_raised():
            return
        raise PermissionError(f"Blocked '{action_name}': {self._raised_reason_locked()}.")

    def _raised_reason_locked(self) -> str:
        if self.startup_park_assumed:
            return ("rig height is unknown since this server started. Check that the rig is down (PSU on for 25 s or more), "
                    "disarm, then use Confirm Rig Parked")
        down_at = self.live_rig_down_at
        if math.isfinite(down_at):
            return f"P2 descent still running, wait {down_at - self._clock():.1f} s"
        stranded = {self.lifted_by.get(t) for t, d in self.down_at.items()
                    if d == math.inf and not self._is_proven_for(self.link, t)} - {None}
        if not stranded:
            return "rig is raised, Park (P2) first"
        over = " and ".join(self._link_labels[s] for s in sorted(stranded))
        return (f"rig was lifted over {over}, and this link is not proven to reach those boards. "
                "Send c8 to identify them and Park (P2) first, or check that the rig is down and use Confirm Rig Parked")

    def require_rig_down_if_hw(self, action_name: str) -> None:
        if self.transport != "sim":
            self._require_rig_down(action_name)

    def _refuse_during_proxy_forward(self, action_name: str) -> None:
        if self.proxy_running and self.proxy_forward:
            raise PermissionError(f"Blocked '{action_name}': FlyPT live forwarding owns motion. Stop the proxy first.")

    @contextmanager
    def _command(self, action_name: str) -> Iterator[int]:
        """Run one command alone. Yields the _stop_epoch to pass to _refuse_if_stopped before each state change."""
        with self.lock:
            epoch = self._stop_epoch
            if self._estops_running:
                raise PermissionError(f"Blocked '{action_name}': E-STOP is still running. Try again.")
        with self._command_lock:
            yield epoch

    @contextmanager
    def _between_frames(self, action_name: str, epoch: int) -> Iterator[None]:
        """Let the A frame in flight finish and hold off the next one. Gives up at once if an E-STOP comes first."""
        while not self._a_tx_lock.acquire(timeout=0.01):
            self._refuse_if_stopped(action_name, epoch)
        try:
            yield
        finally:
            self._a_tx_lock.release()

    def _refuse_if_stopped(self, action_name: str, epoch: int) -> None:
        with self.lock:
            if self._stop_event.is_set():
                raise PermissionError(f"Blocked '{action_name}': the server is shutting down.")
            if self._stop_epoch != epoch:
                raise PermissionError(f"Blocked '{action_name}': E-STOP came first. Try again.")

    def _reset_pose_to_center(self) -> None:
        self.pose = dict.fromkeys(POSE_LIMITS, 0.0)
        self.axis_override = False
        self.target_axes_u16 = [32767] * 6
        self.output_axes_u16 = [32767.0] * 6

    def _stop_motion_sources_locked(self) -> None:
        self.wave["mode"] = "off"
        self.streaming = False
        self.proxy_forward = False

    def _output_u16(self) -> list[int]:
        return [max(0, min(65535, int(round(v)))) for v in self.output_axes_u16]

    def _hold_current_output_position(self) -> None:
        """Freeze target_axes_u16 at current output_axes_u16 so arm/bench/proxy toggles NEVER lurch."""
        self.axis_override = True
        self.target_axes_u16 = self._output_u16()

    def heartbeat(self) -> None:
        with self.lock:
            self._last_heartbeat = self._clock()

    def log_wire(self, direction: str, payload: str, parsed: dict[str, Any] | None = None) -> None:
        entry = {
            "ts": round(time.time(), 3),
            "dir": direction,
            "data": payload.strip(),
            "parsed": parsed,
        }
        with self.lock:
            self.wire_log.append(entry)
            if len(self.wire_log) > 120:
                self.wire_log = self.wire_log[-120:]
            if parsed:
                self.last_parsed[parsed.get("type", "raw")] = parsed

    def _estimated_axes_u16_locked(self) -> list[int]:
        """Where the live rig is: the last output while up, then a straight-line estimate during a timed descent."""
        if self.power_state in ("LIFTING", "LIFTED", "PAUSED"):
            return self._output_u16()
        if not self.rig_raised():
            return [0] * 6
        down_at = self.live_rig_down_at
        left = min(1.0, (down_at - self._clock()) / self._descent_s) if math.isfinite(down_at) else 1.0
        return [int(round(v * left)) for v in self._stopped_at_u16]

    def _shown_axes_locked(self, target: list[int]) -> list[int]:
        if self.transport != "sim":
            return self._estimated_axes_u16_locked()
        if self.proxy_running and not self.proxy_forward and self.proxy_preview_axes_u16 is not None:
            return list(self.proxy_preview_axes_u16)
        return self._output_u16() if self.power_state in ("LIFTED", "LIFTING", "PAUSED") else target

    def _solve_platform(self, axes_u16: list[int], travel_pct: int) -> dict[str, Any]:
        """Where the platform sits for these actuator positions. Reuses the last solution while nothing moves."""
        lengths = tuple(axes_to_lengths(axes_u16, travel_pct))
        last = self._fk_last
        if last is None or last[0] != lengths:
            last = (lengths, compute_fk(lengths, last[1]["pose"] if last else None))
            self._fk_last = last
        fk = last[1]
        return {
            "lengths_mm": [round(v, 2) for v in lengths],
            "u16": axes_u16,
            "base_world": BASE_WORLD,
            "plat_world": fk["plat_world"],
            "rpy": fk["rpy"],
            "feasible": fk["feasible"],
            "residual_mm": fk["residual_mm"],
        }

    def _height_warnings_locked(self) -> list[str]:
        if self.transport == "sim" or not self.rig_raised():
            return []
        if self.startup_park_assumed or (self.power_state == "ESTOPPED" and self.live_rig_down_at == math.inf):
            reason = self._raised_reason_locked()
            return [f"{reason[0].upper()}{reason[1:]}."]
        return []

    def _warnings_locked(self) -> list[str]:
        warnings = self._height_warnings_locked()
        if self.transport == "udp" and self.udp_bind_ip == "0.0.0.0" and self.udp_target_ip == "255.255.255.255":
            warnings.append("macOS 0.0.0.0 -> 255.255.255.255 routes via Wi-Fi! Select your Ethernet interface (en6) in Tab 4.")
        if self.tuning["vel_limit"] < 100:
            warnings.append(f"Insecta 0.4.8-dev vdiv bug (0x0802068a): vel_limit={self.tuning['vel_limit']}% runs FASTER than 100%! Keep vel_limit=100%.")
        return warnings

    def proxy_snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "running": self.proxy_running,
                "listen_port": self.proxy_listen_port,
                "bind_host": self.proxy_bind_host,
                "allow_source_ip": self.proxy_allow_source_ip,
                "forward": self.proxy_forward,
                "scale": self.proxy_scale,
                "packets": self.proxy_packets,
                "dropped_packets": self.proxy_dropped,
                "last_frame": self.proxy_last_frame,
            }

    def get_snapshot(self) -> dict[str, Any]:
        with self.lock:
            commanded = compute_ik(self.pose)
            target = list(self.target_axes_u16) if self.axis_override else commanded["u16"]
            shown_axes = self._shown_axes_locked(target)
            now_s = self._clock()
            raised = self.rig_raised()
            remaining = self.live_rig_down_at - now_s
            down_in_s = max(0.0, round(remaining, 1)) if math.isfinite(remaining) else None
            snap = {
                "ts": round(time.time(), 3),
                "transport": self.transport,
                "armed": self.armed,
                "detached_bench_mode": self.detached_bench_mode,
                "max_slew_u16_per_sec": self.max_slew_u16_per_sec,
                "udp_target_ip": self.udp_target_ip,
                "udp_port": self.udp_port,
                "udp_bind_ip": self.udp_bind_ip,
                "cdc_port": self.cdc_port,
                "cdc_open": self.cdc_fd is not None,
                "power_state": self.power_state,
                "lift_remaining_s": max(0.0, round(self.lift_ready_at - now_s, 1)) if self.power_state == "LIFTING" else 0.0,
                "park_remaining_s": down_in_s or 0.0,
                "rig_down": not raised,
                "live_rig_down": not raised,
                "startup_park_assumed": self.startup_park_assumed,
                "descent_timer_active": any(now_s < d < math.inf for d in self.down_at.values()),
                "rig_down_remaining_s": down_in_s,
                "verified_boards": sorted(self.link.verified_boards),
                "pose": dict(self.pose),
                "axis_override": self.axis_override,
                "target_axes_u16": target,
                "axes_u16": shown_axes,
                "tuning": dict(self.tuning),
                "tactile": {**self.tactile, "bumps": list(self.tactile["bumps"])},
                "stream_hz": self.stream_hz,
                "streaming": self.streaming,
                "wave": {k: self.wave[k] for k in ("mode", "amplitude", "freq_hz")},
                "proxy": self.proxy_snapshot(),
                "spin": {
                    "running": self.spin_running,
                    "board": self.spin_board,
                    "axis": self.spin_axis,
                    "data": dict(self.spin_data),
                },
                "calibration": {
                    "running": self.cal_status["running"],
                    "log": list(self.cal_status["log"][-40:]),
                    "result": self.cal_status["result"],
                },
                "last_parsed": dict(self.last_parsed),
                "warnings": self._warnings_locked(),
                "wire_log": list(self.wire_log[-40:]),
                "legacy_odrive_available": LEGACY_PY.exists(),
            }
            travel = self.tuning["travel"]
        snap["ik"] = {**self._solve_platform(shown_axes, travel), "clamped": commanded["clamped"]}
        return snap

    def broadcast_state(self) -> None:
        with self.lock:
            subs = list(self.subscribers)
        if not subs:
            return
        event = _sse_event(self.get_snapshot())
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                self._replace_oldest_event(q, event)

    @staticmethod
    def _replace_oldest_event(q: queue.Queue, event: bytes) -> None:
        try:
            q.get_nowait()
            q.put_nowait(event)
        except (queue.Empty, queue.Full):
            pass  # The subscriber or another broadcast got there first, and the next one is 80 ms away

    # -- Transport Management (Atomic Swap, Strict IPv4 Validation) --

    def _new_session(self, transport: str, label: str, **details: Any) -> LinkSession:
        self._last_session_id += 1
        self._link_labels[self._last_session_id] = label
        return LinkSession(self._last_session_id, transport, **details)

    def configure_transport(self, mode: str, udp_ip: str | None = None, udp_port: int | None = None,
                            udp_bind_ip: str | None = None, cdc_port: str | None = None) -> dict[str, Any]:
        if mode not in ("sim", "udp", "cdc"):
            raise ValueError(f"Invalid transport mode: {mode}")

        # Validate every field and open the new handle BEFORE parking or touching the old one
        new = NewLink(
            mode=mode,
            udp_ip=_validate_ipv4(udp_ip if udp_ip is not None else self.udp_target_ip, "udp_target_ip"),
            udp_port=_finite_int(udp_port if udp_port is not None else self.udp_port, 1, 65535, "udp_port"),
            udp_bind=_validate_ipv4((udp_bind_ip if udp_bind_ip is not None else self.udp_bind_ip) or "0.0.0.0", "udp_bind_ip"),
            cdc_port=(cdc_port if cdc_port is not None else self.cdc_port).strip(),
        )
        with self.lock:
            self._refuse_link_conflicts_locked(new)
        if mode == "udp":
            self._open_udp(new)
        elif mode == "cdc":
            self._open_cdc(new)

        try:
            with self._command("Transport switch") as epoch:
                self._auto_park(epoch)
                self._swap_transport(new, epoch)
                if mode == "cdc":
                    self.send_raw("c8", expect_reply=True, require_stop_epoch=epoch)  # Learn which board this port is
        except Exception:
            if self.udp_sock is not new.sock or self.cdc_fd != new.cdc_fd:
                new.close()
            raise
        finally:
            self.broadcast_state()
        return {"ok": True, "transport": self.transport, "armed": self.armed, "cdc_port": self.cdc_port}

    def _refuse_link_conflicts_locked(self, new: NewLink) -> None:
        if new.mode == "cdc" and self.cal_status["running"]:
            raise PermissionError("Cannot open USB CDC while 36A Fibre calibration is running")
        if new.mode == "udp" and new.udp_port == self._reserved_proxy_port:
            raise ValueError(f"UDP port {new.udp_port} conflicts with active FlyPT proxy listen port — stop proxy or pick another port")

    def _open_udp(self, new: NewLink) -> None:
        if _hardware_forbidden() and new.udp_ip != "127.0.0.1":
            raise PermissionError(f"INSECTA_NO_HARDWARE=1 forbids UDP to {new.udp_ip}")
        nic = next((i for i in discover_hardware().get("interfaces", []) if i.get("ip") == new.udp_bind), {})
        if new.udp_bind == "127.0.0.1":
            nic = {"network": "127.0.0.0/8"}
        if nic.get("network"):
            new.nic_network = ipaddress.IPv4Network(nic["network"])
        new.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            new.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            new.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if sys.platform == "darwin" and nic.get("iface"):
                # macOS routes 255.255.255.255 out the default route (en0/Wi-Fi)
                # even after bind(ip, 0) unless IP_BOUND_IF (25) pins the NIC.
                idx = socket.if_nametoindex(nic["iface"])
                new.sock.setsockopt(socket.IPPROTO_IP, 25, struct.pack("I", idx))
            new.sock.bind((new.udp_bind, 0))
            new.sock.setblocking(False)
        except OSError:
            new.sock.close()
            raise

    def _resolve_cdc_port(self, port: str) -> str:
        """The real USB port to open. Test PTYs need the allow_test_cdc constructor flag, which HTTP cannot set."""
        if not port:
            found = sorted(glob.glob("/dev/cu.usbmodem*"))
            if not found:
                raise RuntimeError("No /dev/cu.usbmodem* device found")
            port = found[0]
        if self._allow_test_cdc and re.fullmatch(r"/dev/(ttys\d+|pts/\d+)", port):
            return port
        if not re.fullmatch(r"/dev/cu\.usbmodem[\w.-]+", port):
            raise ValueError(f"cdc_port must be a /dev/cu.usbmodem* device, got {port!r}")
        if _hardware_forbidden():
            raise PermissionError(f"INSECTA_NO_HARDWARE=1 forbids opening {port}")
        return port

    def _open_cdc(self, new: NewLink) -> None:
        if self._serial_factory is not None:
            new.cdc_port = new.cdc_port or "serial_factory"
            stream = self._serial_factory(new.cdc_port)
            new.cdc_fd, new.cdc_close = stream.fileno(), stream.close
            return
        new.cdc_port = self._resolve_cdc_port(new.cdc_port)
        fd = os.open(new.cdc_port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            attrs = termios.tcgetattr(fd)
            attrs[0] = attrs[1] = attrs[3] = 0
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except Exception:
            os.close(fd)
            raise
        new.cdc_fd, new.cdc_close = fd, lambda: os.close(fd)

    def _auto_park(self, epoch: int) -> None:
        """Before leaving a live link, disarm and park over it."""
        with self.lock:
            self._refuse_if_stopped("Transport switch", epoch)
            if self.transport == "sim" or self.power_state not in ("LIFTING", "LIFTED", "PAUSED"):
                return
            self._tx_epoch += 1
            self.armed = False
            self.detached_bench_mode = False
            self._stop_motion_sources_locked()
            self._stopped_at_u16 = self._output_u16()
            self.power_state = "PARKING"
            self._reset_pose_to_center()
        sent = self._send_park_frames(epoch)
        self.log_wire("SYS" if sent >= 2 else "ERR", f"Auto-park before switching transport ({sent}/3 sent)")
        if sent < 2:
            with self.lock:
                self._refuse_if_stopped("Transport switch", epoch)
                self.power_state = "ESTOPPED"
            raise CriticalStopFailure(
                "AUTO-PARK TX FAILED, so the switch was cancelled and the rig may still be moving. Hit E-STOP or the "
                "physical AC cutoff. If this link is dead, switch again to leave it."
            )

    def _swap_transport(self, new: NewLink, epoch: int) -> None:
        with self._io_lock, self.lock:
            self._refuse_if_stopped("Transport switch", epoch)  # The E-STOP still needs the old link
            self._refuse_link_conflicts_locked(new)
            old_closers = self._install_link_locked(new)
            self.armed = False
            self.detached_bench_mode = False
            self._stop_motion_sources_locked()
            self.power_state = "PARKED" if new.mode == "sim" and self.startup_park_assumed else self._grounded_state_locked()
            self._reset_pose_to_center()
            self.log_wire("SYS", f"{new.label()} open (DISARMED)" if new.mode != "sim"
                          else "Simulation / Dry-Run mode active (no hardware output)")
        for closer in old_closers:
            _close_quietly(closer)

    def _install_link_locked(self, new: NewLink) -> list[Callable[[], None] | None]:
        """Point the controller at new handles. Needs _io_lock and self.lock. Returns closers for the old handles."""
        old_closers = [self.udp_sock.close if self.udp_sock else None, self._cdc_close]
        self._tx_epoch += 1
        self.udp_sock = new.sock
        self.cdc_fd, self._cdc_close = new.cdc_fd, new.cdc_close
        self.transport = new.mode
        self.udp_target_ip, self.udp_port, self.udp_bind_ip = new.udp_ip, new.udp_port, new.udp_bind
        self.cdc_port = new.cdc_port
        self.link = self._new_session(new.mode, new.label(), target_ip=new.udp_ip, nic_network=new.nic_network)
        return old_closers

    # -- Arm / Disarm / Bench Mode / Confirm Parked --

    def set_safety(self, armed: bool | None = None, detached_bench_mode: bool | None = None,
                   max_slew: float | None = None, confirm_parked: bool | None = None) -> dict[str, Any]:
        # Validate ALL inputs BEFORE mutating any safety state (atomic validation!)
        clean_slew = _finite_float(max_slew, 2000.0, 25000.0, "max_slew_u16_per_sec") if max_slew is not None else None
        for name, val in (("armed", armed), ("detached_bench_mode", detached_bench_mode), ("confirm_parked", confirm_parked)):
            if val is not None and not isinstance(val, bool):
                raise ValueError(f"{name} must be a boolean")
        if armed is False:
            detached_bench_mode = None  # Disarming always leaves bench mode, whatever else the payload asks for
        if confirm_parked and armed:
            raise PermissionError("Blocked 'Confirm Rig Parked': confirm first, then arm in a separate request.")

        if armed or detached_bench_mode or confirm_parked:
            with self._command("Arm / Bench Mode") as epoch:
                self._apply_safety(armed, detached_bench_mode, clean_slew, bool(confirm_parked), epoch)
        else:
            with self._command_lock:  # Disarm is never refused, not even during an E-STOP
                self._apply_safety(armed, detached_bench_mode, clean_slew)
        self.broadcast_state()
        return {
            "ok": True,
            "armed": self.armed,
            "detached_bench_mode": self.detached_bench_mode,
            "max_slew_u16_per_sec": self.max_slew_u16_per_sec,
            "startup_park_assumed": self.startup_park_assumed,
        }

    def _apply_safety(self, armed: bool | None, detached_bench_mode: bool | None, clean_slew: float | None,
                      confirm_parked: bool = False, epoch: int | None = None) -> None:
        need_stop = False
        with self.lock:
            if epoch is not None:
                self._refuse_if_stopped("Arm / Bench Mode", epoch)
            if confirm_parked:
                self._confirm_parked_locked()
            if armed is True:
                self._arm_locked()
            elif armed is False:
                need_stop = self._disarm_locked()
            if detached_bench_mode is not None:
                self._set_bench_mode_locked(detached_bench_mode)
            if clean_slew is not None:
                self.max_slew_u16_per_sec = clean_slew
            stop_epoch = self._stop_epoch
        if need_stop:
            self._send_disarm_stop(stop_epoch)

    def _confirm_parked_locked(self) -> None:
        """The operator has looked: the rig is down."""
        now = self._clock()
        if self.armed or self._estops_running or self.power_state in ("LIFTING", "LIFTED", "PAUSED"):
            raise PermissionError(
                "Blocked 'Confirm Rig Parked': disarm and Park (P2) first. "
                f"Rig is {self.power_state} and {'ARMED' if self.armed else 'DISARMED'}."
            )
        if any(now < d < math.inf for d in self.down_at.values()):
            raise PermissionError("Blocked 'Confirm Rig Parked': a P2 descent is still running. Wait for it to finish.")
        self.down_at = dict.fromkeys(ALL_BOARDS, 0.0)
        self.startup_park_assumed = False
        self.crushed_by = {t: s - {0} for t, s in self.crushed_by.items() if s - {0}}
        if self.transport != "sim":
            self.power_state = "PARKED"
        self.log_wire("SYS", "Operator confirmed the rig is parked")

    def _arm_locked(self) -> None:
        if self.transport == "sim":
            raise ValueError("Switch transport to UDP or USB CDC before arming hardware")
        if self.cal_status["running"]:
            raise PermissionError("Cannot ARM motion transport while 36A Fibre calibration is running")
        self.armed = True
        self._last_heartbeat = self._clock()
        if self.power_state in ("LIFTED", "PAUSED"):
            self._hold_current_output_position()
        self.log_wire("SYS", "Hardware output ARMED")

    def _disarm_locked(self) -> bool:
        """Returns True when stop frames have to go out: A frames stopping halts UDP motion, but not USB or a P 3."""
        self.armed = False
        self.detached_bench_mode = False
        self._tx_epoch += 1
        self._stop_motion_sources_locked()
        self._bench_move_until = 0.0
        self.log_wire("SYS", "Hardware output DISARMED")
        if self.transport == "sim" or self.power_state not in ("LIFTING", "LIFTED", "PAUSED"):
            self.axis_override = False
            return False
        # An E-STOP sends its own P 1, and extra ones would toggle hold_zero
        need_stop = not self._estops_running and (self.transport == "cdc" or self.power_state == "LIFTING")
        if self.power_state == "LIFTED":
            self.power_state = "PAUSED"
            self._hold_current_output_position()
        elif self.power_state == "LIFTING":
            self._stopped_at_u16 = self._output_u16()
            self.power_state = "ESTOPPED"
        if need_stop:
            self._mark_p1_locked()
        return need_stop

    def _set_bench_mode_locked(self, enabled: bool) -> None:
        self.detached_bench_mode = enabled
        if not enabled:
            if self.power_state in ("LIFTED", "PAUSED"):
                self._hold_current_output_position()
            else:
                self.axis_override = False
                self.target_axes_u16 = compute_ik(self.pose)["u16"]
        self.log_wire("SYS", f"Detached Bench Mode: {'ON' if enabled else 'OFF'}")

    def _send_disarm_stop(self, epoch: int) -> None:
        cmd = "P 1" if self.transport == "cdc" else "P1"
        stops = 0
        for i in range(2):
            stops += self.send_raw(cmd, flush_cdc=(i == 0), require_stop_epoch=epoch)[0]
            self._sleep(0.01)
        with self.lock:
            superseded = self._stop_epoch != epoch
        if stops == 0 and not superseded:
            self.broadcast_state()
            raise CriticalStopFailure("DISARM STOP TX FAILED — HIT PHYSICAL AC CUTOFF IMMEDIATELY!")

    # -- Wire TX --

    def _transmit(self, link: LinkSession, payload: bytes, flush_cdc: bool, superseded: Callable[[], bool]) -> bool:
        """Put one payload on the wire, whole or not at all. False when superseded. Raises OSError when the link fails."""
        if link.transport == "cdc":
            return self._transmit_cdc(payload, flush_cdc, superseded)
        with self._io_lock:
            if superseded():
                return False
            if self.udp_sock is None:
                raise OSError("UDP socket is not open")
            self.udp_sock.sendto(payload, (self.udp_target_ip, self.udp_port))
            return True

    def _transmit_cdc(self, payload: bytes, flush_first: bool, superseded: Callable[[], bool]) -> bool:
        deadline = time.monotonic() + CDC_WRITE_TIMEOUT_S
        while True:
            with self._io_lock:
                if superseded():
                    return False
                fd = self.cdc_fd
                if fd is None:
                    raise OSError("USB CDC port is not open")
                if self._write_whole_line(fd, payload, flush_first):
                    return True
            if time.monotonic() >= deadline:
                raise TimeoutError("CDC write timed out")
            try:
                select.select([], [fd], [], RX_POLL_S)
            except ValueError as exc:
                raise OSError("USB CDC port was closed") from exc

    @staticmethod
    def _write_whole_line(fd: int, payload: bytes, flush_first: bool) -> bool:
        """Write one line under a single _io_lock hold so no other frame can land inside it. False if the port is full."""
        if flush_first:
            try:
                termios.tcflush(fd, termios.TCOFLUSH)
            except (OSError, termios.error):
                pass
        try:
            sent = os.write(fd, payload)
        except BlockingIOError:
            return False
        deadline = time.monotonic() + 0.05
        while sent < len(payload):  # Practically never: a line is far smaller than the port's buffer
            if time.monotonic() >= deadline:
                raise TimeoutError("CDC write stalled inside a line")
            try:
                sent += os.write(fd, payload[sent:])
            except BlockingIOError:
                time.sleep(0.001)
        return True

    def _superseded_check(self, link: LinkSession, epoch: int | None, stop_epoch: int | None) -> Callable[[], bool]:
        return lambda: (
            self.link is not link
            or (epoch is not None and self._tx_epoch != epoch)
            or (stop_epoch is not None and self._stop_epoch != stop_epoch)
        )

    def send_raw(self, line: str, expect_reply: bool = False, quiet: bool = False,
                 flush_cdc: bool = False, require_epoch: int | None = None,
                 require_stop_epoch: int | None = None) -> tuple[bool, list[str]]:
        """
        Send one CR-terminated ASCII command.
        `require_epoch` (live motion) and `require_stop_epoch` (Park and queries, which only an E-STOP may cancel) are
        checked inside `_io_lock`, so nothing can transmit after the stop that overtook it.
        Callers that expect a reply hold _command_lock, so replies cannot reach the wrong command.
        """
        clean = _validate_ascii_line(line)
        with self.lock:
            link = self.link
            reply_epoch = self._stop_epoch if require_stop_epoch is None else require_stop_epoch
        superseded = self._superseded_check(link, require_epoch, require_stop_epoch)
        if superseded():
            return False, []
        if not quiet:
            self.log_wire("TX", f"[{link.transport}] {clean}")
        if link.transport == "sim":
            return True, self._simulated_replies(clean)
        if expect_reply:
            self._drain_rx(link)
        try:
            if not self._transmit(link, (clean + "\r").encode("ascii"), flush_cdc, superseded):
                return False, []
        except OSError as exc:
            self.log_wire("ERR", f"{link.transport.upper()} send failed: {exc}")
            return False, []
        if not expect_reply:
            return True, []
        with self.lock:
            link.c8_sent = link.c8_sent or clean == "c8"
            link.query_axis = clean[4:] if clean.startswith(("C 7 ", "C 8 ")) else link.query_axis
        return True, self._collect_replies(link, clean, reply_epoch)

    def send_udp_batch(self, lines: list[str], quiet: bool = True,
                       require_epoch: int | None = None) -> bool:
        """
        Send multiple CR-terminated native ODrive UART4 ASCII commands as ONE atomic UDP datagram
        through the transparent USR-TCP232-T2 Ethernet-to-UART bridge (avoids overflowing the
        bridge's small embedded UDP rx queue while keeping every line strictly validated).
        """
        cleaned = [_validate_ascii_line(ln) for ln in lines if ln]
        if not cleaned:
            return True
        with self.lock:
            link = self.link
        superseded = self._superseded_check(link, require_epoch, None)
        if superseded():
            return False
        if not quiet:
            self.log_wire("TX", f"[{link.transport}] {' ; '.join(cleaned)}")
        if link.transport != "udp":
            return link.transport == "sim"
        try:
            return self._transmit(link, ("\r".join(cleaned) + "\r").encode("ascii"), False, superseded)
        except OSError as exc:
            self.log_wire("ERR", f"UDP send failed: {exc}")
            return False

    def _simulated_replies(self, clean: str) -> list[str]:
        canned = {"c8": "D1 T999 0 35700666019926"}
        if clean.startswith("C 8 "):
            canned[clean] = "D1 T1001 0 4 4096 1 1 25 15 70 1.25 30 150 1 1 2 600"
        reply = canned.get(clean)
        if reply is None:
            return []
        self.log_wire("RX", reply, parse_insecta_reply(reply))
        return [reply]

    def _read_rx(self, link: LinkSession) -> list[tuple[str, str | None]] | None:
        """Read whatever is waiting without blocking. Returns (line, source IP) pairs, or None when nothing was."""
        source: str | None = None
        with self._io_lock:
            if self.link is not link:
                return None
            try:
                if link.transport == "udp" and self.udp_sock is not None:
                    data, addr = self.udp_sock.recvfrom(2048)
                    source = addr[0]
                elif link.transport == "cdc" and self.cdc_fd is not None:
                    data = os.read(self.cdc_fd, 4096)
                else:
                    return None
            except OSError:
                return None
        if not data and source is None:
            return None
        if link.transport == "cdc":
            data, sep, tail = (link.rx_tail + data).rpartition(b"\n")
            link.rx_tail = tail[-4096:]
            data += sep
        lines = (ln.strip() for ln in data.decode("ascii", "ignore").splitlines())
        return [(ln, source) for ln in lines if ln]

    def _drain_rx(self, link: LinkSession) -> None:
        """Take in replies that arrived after their query gave up waiting, so the next query cannot mistake them for its own."""
        deadline = time.monotonic() + 0.025
        for _ in range(4096):
            pending = self._read_rx(link)
            if pending is None:
                return
            for line, source in pending:
                self._handle_reply(link, line, source)
            if time.monotonic() >= deadline:
                return

    def _collect_replies(self, link: LinkSession, cmd: str, stop_epoch: int) -> list[str]:
        """Wait for replies in slices short enough to notice an E-STOP. The wait never holds _io_lock."""
        handle = self.udp_sock if link.transport == "udp" else self.cdc_fd
        board_wide = cmd == "c8" or cmd.startswith("C 8 ")
        replies: list[str] = []
        boards: set[int] = set()
        deadline = time.monotonic() + REPLY_WAIT_S
        while handle is not None and self._stop_epoch == stop_epoch:
            left = deadline - time.monotonic()
            if left <= 0.0 or (board_wide and len(boards) == len(ALL_BOARDS)):
                break
            try:
                ready, _, _ = select.select([handle], [], [], min(left, RX_POLL_S))
            except (OSError, ValueError):
                break
            for line, source in (self._read_rx(link) or []) if ready else []:
                if not replies:
                    deadline = min(deadline, time.monotonic() + REPLY_COALESCE_S)
                replies.append(line)
                board = self._handle_reply(link, line, source)
                if board is not None:
                    boards.add(board)
        return replies

    def _handle_reply(self, link: LinkSession, line: str, source: str | None) -> int | None:
        """Log and record one reply line. Returns the board it identifies, if it identifies one."""
        parsed = parse_insecta_reply(line)
        self.log_wire("RX", f"({source}) {line}" if source else line, parsed)
        if parsed is None:
            return None
        with self.lock:
            if self.link is not link:
                return None
            if parsed["type"] == "serial":
                if not self._note_board_serial(link, parsed["serial_dec"], source):
                    return None
                board = BOARD_BY_SERIAL[parsed["serial_dec"]]
                self._record_for_board_locked(str(board), "serial", parsed)
                return board
            if source is not None and not link.trusts_source(source):
                if link.source_conflict:
                    self._distrust_link_locked(link)
                return None
            if parsed["type"] == "config_dump" and parsed["drive_id"] in ALL_BOARDS:
                self._record_for_board_locked(str(parsed["drive_id"]), link.query_axis, parsed)
                return parsed["drive_id"]
            if parsed["type"] == "status" and link.transport == "cdc":
                self._record_for_board_locked("cdc", str(parsed["axis"]), parsed)
        return None

    def _record_for_board_locked(self, board: str, slot: str | None, parsed: dict[str, Any]) -> None:
        """File a reply under last_parsed["boards"][board]: "serial", or "0"/"1" for per-axis replies."""
        if slot not in ("serial", "0", "1"):
            return
        entry = dict(self.last_parsed["boards"].get(board, {}))
        entry[slot] = parsed if slot == "serial" else {**entry.get(slot, {}), parsed["type"]: parsed}
        self.last_parsed["boards"] = {**self.last_parsed["boards"], board: entry}

    # -- Subprocess Kill Helpers (Serial-Pinned Synchronous Fibre Abort, Zero Launch Race) --

    def _append_cal_log(self, status: dict[str, Any], line: str) -> None:
        with self.lock:
            status["log"] = [*status["log"], line][-MAX_CAL_LOG_LINES:]

    def _kill_fibre_procs(self) -> tuple[bool, bool]:
        """Returns (killed_cal, idle_abort_ok). Synchronously commands ODrive IDLE when aborting calibration."""
        with self._proc_lock:
            self._cal_gen += 1
            spin, cal = self._spin_proc, self._cal_proc
            cal_board, cal_axis = self._cal_board, self._cal_axis
            self._spin_proc = self._cal_proc = None
            self._cal_board = self._cal_axis = None
            killed_cal = cal is not None and cal.poll() is None
            _stop_process(cal, 0.5)
            _stop_process(spin, 0.5)

        with self.lock:
            self.spin_running = False
            if killed_cal:
                self.cal_status["running"] = False
                self._append_cal_log(self.cal_status, "ABORTED BY E-STOP — commanding target ODrive axis to IDLE!")
                self.cal_status["result"] = {"ok": False, "aborted": True}
        return killed_cal, not killed_cal or self._command_axis_idle(cal_board, cal_axis)

    @staticmethod
    def _command_axis_idle(board: str | None, axis: str | None) -> bool:
        if board not in EXPECTED_BOARD_SERIALS or axis not in ("axis0", "axis1") or not LEGACY_PY.exists():
            return False
        exp_sn = EXPECTED_BOARD_SERIALS[board]
        idle_script = (
            "import sys, odrive\n"
            f"o = odrive.find_any(serial_number='{exp_sn:012X}', timeout=5)\n"
            f"assert o.serial_number == {exp_sn}\n"
            f"getattr(o, {axis!r}).requested_state = 1\n"
        )
        try:
            _refuse_real_fibre()
            res = subprocess.run([str(LEGACY_PY), "-c", idle_script], env=_fibre_env(),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=7)
        except (OSError, subprocess.SubprocessError):
            return False
        return res.returncode == 0

    # -- High-level Insecta Power Commands --

    def _tuning_line(self, tuning: dict[str, int] | None = None) -> str:
        with self.lock:
            t = tuning or self.tuning
            # vel_limit stays pinned to 100: 0x0802068a divides by it, so lower values run faster
            return f"G 0 100 {t['accel']} {t['gain']} {t['response']} {t['rpm_gain']} {t['travel']}"

    def _send_tuning(self, tuning: dict[str, int] | None = None, **send_opts: Any) -> bool:
        """Send G, which undoes the vel_limit crush P 1 leaves behind. Callers hold _command_lock or are the E-STOP."""
        with self.lock:
            link, epoch = self.link, self._stop_epoch
        ok, _ = self.send_raw(self._tuning_line(tuning), **send_opts)
        if ok:
            self._clear_crush(link, epoch)
        return ok

    def _send_park_frames(self, epoch: int) -> int:
        """
        Send P 2 three times, then start the descent timer of every board this link is proven to reach. Returns how many
        frames went out. Firmware swallows a lone P 2 after 150 ms without A frames, so fewer than two is not a park.
        """
        with self.lock:
            link = self.link
            crushed = link.transport != "sim" and bool(self.crushed_by)
            decaying_s = (self._last_p1_at + P1_DECAY_S - self._clock()) if crushed else 0.0
        if decaying_s > 0.0:
            self._sleep(decaying_s)
        # Flush once, on whichever frame goes first: flushing at P 2 would discard the G queued ahead of it.
        flush = link.transport == "cdc"
        if crushed:
            flush = not self._send_tuning(flush_cdc=flush, require_stop_epoch=epoch) and flush
        sent = 0
        for i in range(3):
            ok, _ = self.send_raw("P 2" if link.transport == "cdc" else "P2", quiet=(i > 0),
                                  flush_cdc=(i == 0 and flush), require_stop_epoch=epoch)
            sent += ok
            if self._stop_epoch != epoch:
                break
            if link.transport != "sim":
                self._sleep(0.03)  # Also after the last frame: a flush or close right behind it would discard it
        with self.lock:
            if link.transport != "sim" and self._stop_epoch == epoch:
                if sent >= 2:
                    self._start_descent_locked(link)
                elif sent:
                    self._forget_descents_locked()
        return sent

    def power_command(self, action: str) -> dict[str, Any]:
        if action == "estop":
            return self._estop()
        run = {"park": self._park, "pause": self._pause, "lift": self._lift, "resume": self._resume}.get(action)
        if run is None:
            raise ValueError(f"Unknown power action: {action}")
        with self._command(f"Power '{action}'") as epoch:
            run(epoch)
        self.broadcast_state()
        return {"ok": True, "power_state": self.power_state, "armed": self.armed}

    def _estop(self) -> dict[str, Any]:
        with self.lock:
            self._estops_running += 1  # Refuses new commands until the cleanup is done too
            self._stop_epoch += 1
            self._tx_epoch += 1
            epoch, link = self._stop_epoch, self.link  # No switch can replace the link any more: it checks the epoch
            self._enter_estop_locked()
        try:
            return self._run_estop(link, epoch)
        finally:
            with self.lock:
                self._estops_running -= 1
            self.broadcast_state()

    def _enter_estop_locked(self) -> None:
        self.armed = False
        self.detached_bench_mode = False
        self._stop_motion_sources_locked()
        self.lift_ready_at = 0.0
        self._bench_move_until = 0.0
        if self.transport != "sim":
            self._stopped_at_u16 = self._estimated_axes_u16_locked()
            if self.transport == "cdc":
                self._mark_p1_locked()
            else:
                self._forget_descents_locked()
        self.power_state = "ESTOPPED"
        self._reset_pose_to_center()

    def _run_estop(self, link: LinkSession, epoch: int) -> dict[str, Any]:
        needed = {"sim": 0, "udp": 2, "cdc": 1}[link.transport]  # The latch swallows a lone UDP P2
        with self._estop_tx_lock:
            sent = self._sent_by_overlapping_estop(epoch)
            if sent is None:
                sent = self._send_estop_frames(link)
                with self.lock:
                    self._estop_done = (self._stop_epoch, sent) if sent >= needed else None
        with self.lock:
            if link.transport == "udp" and sent >= needed and self._stop_epoch == epoch:
                self._start_descent_locked(link)
        # Stop frames go out before the slow libusb/Fibre cleanup.
        killed_cal, cal_idle_ok = self._kill_fibre_procs()
        if killed_cal and not cal_idle_ok:
            self.log_wire("ERR", "E-STOP FIBRE IDLE ABORT FAILED — HIT PHYSICAL AC CUTOFF IMMEDIATELY!")
            raise CriticalStopFailure("CALIBRATION IDLE ABORT FAILED — HIT PHYSICAL AC CUTOFF IMMEDIATELY!")
        if sent < needed:
            self.log_wire("ERR", f"E-STOP TX FAILED ({sent} stop frames sent) — HIT PHYSICAL AC CUTOFF IMMEDIATELY!")
            raise CriticalStopFailure("SOFTWARE E-STOP TX FAILED — HIT PHYSICAL AC CUTOFF IMMEDIATELY!")
        self.log_wire("SYS", f"E-STOP EXECUTED ({sent} stop frames sent, hardware DISARMED)")
        return {"ok": True, "power_state": "ESTOPPED", "armed": False, "tx_sent": sent}

    def _sent_by_overlapping_estop(self, epoch: int) -> int | None:
        """Frames an E-STOP that was still sending when this one began already put out. More P 1 would toggle hold_zero."""
        with self.lock:
            done = self._estop_done
        return done[1] if done is not None and done[0] >= epoch else None

    def _send_estop_frames(self, link: LinkSession) -> int:
        """USB freezes with P 1 twice, 10 ms apart. UDP reaches every board, so it parks with P 2."""
        if link.transport == "cdc":
            cmd, n_frames, spacing = "P 1", 2, 0.01
        else:
            cmd, n_frames, spacing = "P2", 5, 0.03
            with self.lock:
                crushed = link.transport == "udp" and bool(self.crushed_by)
            if crushed:
                self._send_tuning()  # Without it P 2 crawls. The P 2 frames follow at once, whether or not this got out
        sent = 0
        for i in range(n_frames):
            sent += self.send_raw(cmd, quiet=(i > 0), flush_cdc=(i == 0 and link.transport == "cdc"))[0]
            if link.transport != "sim" and i + 1 < n_frames:
                self._sleep(spacing)
        return sent

    def _park(self, epoch: int) -> None:
        # A failed park has to restore exactly what was sent
        with self._between_frames("P2 Park", epoch), self.lock:
            self._refuse_if_stopped("P2 Park", epoch)
            self._tx_epoch += 1
            live = self.transport != "sim"
            before = (self.power_state, self.lift_ready_at, list(self.output_axes_u16), self._stopped_at_u16)
            self._stop_motion_sources_locked()
            self.lift_ready_at = 0.0
            self._bench_move_until = 0.0
            if live:
                self._stopped_at_u16 = self._estimated_axes_u16_locked()
            self._reset_pose_to_center()
            self.power_state = "PARKING" if live else "PARKED"
        sent = self._send_park_frames(epoch)
        if not live:
            return
        with self.lock:
            if self._stop_epoch != epoch:
                raise RuntimeError("Park superseded by E-STOP")
            if sent >= 2:
                self.power_state = self._grounded_state_locked()  # ESTOPPED if this link may not reach every board
                return
            self._undo_failed_park_locked(sent, *before)
        self.log_wire("ERR", f"PARK TX FAILED ({sent}/3 sent) — DISARMED; HIT PHYSICAL AC CUTOFF!")
        self.broadcast_state()
        raise CriticalStopFailure("PARK TX FAILED — DISARMED! Verify transport or hit physical AC cutoff.")

    def _undo_failed_park_locked(self, sent: int, state: str, lift_ready_at: float, output: list[float],
                                 stopped_at: list[int]) -> None:
        self.armed = False
        self.detached_bench_mode = False
        if sent:
            self.power_state = "ESTOPPED"
            return
        self.power_state = state
        self.lift_ready_at = lift_ready_at
        self.output_axes_u16 = output
        self._stopped_at_u16 = stopped_at
        if state in ("LIFTED", "PAUSED"):
            self.power_state = "PAUSED"
            self._hold_current_output_position()

    def _pause(self, epoch: int) -> None:
        with self.lock:
            self._refuse_if_stopped("P1 Freeze", epoch)
            if self.power_state in ("LIFTING", "PARKING"):
                raise ValueError(f"Cannot Freeze while {self.power_state}; click P2 Park or E-STOP instead.")
            usb = self.transport == "cdc"
            if usb:
                if self.power_state not in ("LIFTED", "PAUSED"):
                    raise ValueError(f"Nothing to Freeze: rig is {self.power_state}.")
                self.require_motion_armed("P1 Freeze")
                self._mark_p1_locked()
            self._tx_epoch += 1
            tx_epoch = self._tx_epoch
            self._stop_motion_sources_locked()
            if self.power_state == "LIFTED":
                self.power_state = "PAUSED"
                self._hold_current_output_position()
        if not usb:
            self.log_wire("SYS", "PAUSED (motion stream frozen — 150ms charge_pump holds zero velocity)")
        elif not self.send_raw("P 1", flush_cdc=True, require_epoch=tx_epoch)[0]:
            self._refuse_if_stopped("P1 Freeze", epoch)
            self.broadcast_state()
            raise RuntimeError("P1 Freeze TX failed. The A stream has stopped, so the rig holds within 150 ms. Check the USB link.")

    def _lift(self, epoch: int) -> None:
        with self.lock:
            self._refuse_if_stopped("P3 Lift", epoch)
            self._require_lift_allowed_locked()
            self._tx_epoch += 1
            tx_epoch, link = self._tx_epoch, self.link
            before = (self.power_state, self.lift_ready_at, dict(self.down_at), dict(self.lifted_by))
            self._stop_motion_sources_locked()
            self._reset_pose_to_center()
            if link.transport == "sim":
                self.power_state = "LIFTED"
                self.lift_ready_at = 0.0
                return
            self.power_state = "LIFTING"
            self.lift_ready_at = self._clock() + LIFT_SETTLE_S
            self._mark_lifting_locked(link)  # Before any P 3 byte goes out
        tuned, lifted = self._send_lift_frames(link, epoch, tx_epoch)
        with self.lock:
            intact = self._stop_epoch == epoch
            if lifted and intact and self.crushed_by:
                self.lift_ready_at = self._clock() + LIFT_CRAWL_S
            elif not lifted and intact and tuned:
                self.power_state = "ESTOPPED"  # G went out, and P 3 may have
                self.lift_ready_at = 0.0
            elif not lifted and intact:
                self.power_state, self.lift_ready_at, self.down_at, self.lifted_by = before
        if not lifted:
            self.broadcast_state()
            raise RuntimeError(f"P3 Lift aborted: {link.transport.upper()} TX failed or superseded by stop")

    def _require_lift_allowed_locked(self) -> None:
        self.require_motion_armed("P3 Lift")
        if self.cal_status["running"]:
            raise PermissionError("Blocked P3 Lift: 36A Fibre calibration is currently running!")
        # Firmware 0x08010364 sign bug: calling P 3 when pos > 1.2*target drives UPWARD into upper stop!
        if self.transport != "sim" and self.power_state in ("LIFTING", "LIFTED", "PAUSED", "PARKING"):
            raise PermissionError(
                f"Blocked P3 Lift from {self.power_state}: Insecta 0.4.8-dev sign bug (0x08010364) drives UPWARD "
                "into the upper limit if P3 is called above center. Park (P2) and wait for PARKED first!"
            )
        self.require_rig_down_if_hw("P3 Lift")

    def _send_lift_frames(self, link: LinkSession, epoch: int, tx_epoch: int) -> tuple[bool, bool]:
        """
        Send G 0 100 ... ahead of P 3: it pins vel_limit=100 (0x0802068a) and undoes a P 1 crush.
        Returns (G sent, P 3 sent). UDP carries both in one datagram, so there they are always equal.
        """
        if link.transport == "udp":
            ok = self.send_udp_batch([self._tuning_line(), "P3"], quiet=False, require_epoch=tx_epoch)
            if ok:
                self._clear_crush(link, epoch)
            return ok, ok
        if not self._send_tuning(require_epoch=tx_epoch):
            return False, False
        return True, self.send_raw("P 3", require_epoch=tx_epoch)[0]

    def _resume(self, epoch: int) -> None:
        with self.lock:
            self._refuse_if_stopped("P0 Resume", epoch)
            self.require_motion_armed("P0 Resume")
            if self.power_state != "PAUSED":
                raise ValueError("Can only resume from PAUSED state; use P3 Lift from PARKED or ESTOPPED")
            tx_epoch = self._tx_epoch
            self._hold_current_output_position()
            if self.transport == "sim":
                self.power_state = "LIFTED"
                return
            decaying_s = self._last_p1_at + P1_DECAY_S - self._clock()
        if decaying_s > 0.0:
            self._sleep(decaying_s)
        tuned = self._send_tuning(require_epoch=tx_epoch)
        with self.lock:
            intact = tuned and self._tx_epoch == tx_epoch
            if intact:
                self._unlatch_pending = True
                self.power_state = "LIFTED"
        if intact:
            with self._between_frames("P0 Resume", epoch):
                self._step_slew_and_send(0.0)
        with self.lock:
            intact = self._tx_epoch == tx_epoch
            resumed = intact and self.power_state == "LIFTED" and not self._unlatch_pending
            if intact and not resumed:
                self.power_state = "PAUSED"
        if not resumed:
            self.broadcast_state()
            raise RuntimeError("P0 Resume TX failed or superseded by stop")
        self.log_wire("SYS", "RESUMED motion output (G 0 -> A 1..6 -> P0)")

    def _send_a_frame(self, tr: str, axes: list[int], tuning: str | None, epoch: int) -> int:
        """Send one six-axis frame. Returns how many axes went out: all or none on UDP, possibly fewer on USB."""
        lines = [f"A {idx} {val}" for idx, val in enumerate(axes, start=1)]
        if tr != "cdc":
            batch = [tuning, *lines] if tuning else lines
            return 6 if self.send_udp_batch(batch, quiet=True, require_epoch=epoch) else 0
        for sent, ln in enumerate(lines):
            if not self.send_raw(ln, quiet=True, require_epoch=epoch)[0]:
                return sent
        return 6

    def _step_slew_and_send(self, dt: float, proxy_axes: list[int] | None = None, proxy_tuning: str | None = None) -> bool:
        """
        Only writer of A frames. Slews toward the target, sends, and then records only the axes that went out, so
        output_axes_u16 never runs ahead of the rig. Clears the firmware latch with A -> 20 ms -> P 0 after a gap.
        While FlyPT forwarding owns motion, worker calls only repeat the last output to keep the latch open.
        """
        with self._a_tx_lock:
            with self.lock:
                hw = self.transport != "sim"
                if self.power_state != "LIFTED" or (hw and not self.armed):
                    return False
                now_tx = self._clock()
                gap = now_tx - self._last_a_tx_ts
                if proxy_axes is not None:
                    if not (self.proxy_running and self.proxy_forward):
                        return False
                    self.axis_override = True
                    self.target_axes_u16 = list(proxy_axes)
                    max_dt = 0.05
                elif self.proxy_running and self.proxy_forward:
                    if gap < PROXY_HOLD_AFTER_S and not (hw and self._unlatch_pending):
                        return False
                    max_dt = 0.0
                else:
                    max_dt = 1.5 / self.stream_hz
                epoch = self._tx_epoch
                target = list(self.target_axes_u16) if self.axis_override else compute_ik(self.pose)["u16"]
                dt_c = max(0.0, min(dt, now_tx - self._last_slew_ts, max_dt))
                max_step = self.max_slew_u16_per_sec * dt_c
                before = self.output_axes_u16
                stepped = [
                    out + max(-max_step, min(max_step, float(tgt) - out)) for out, tgt in zip(before, target)
                ]
                axes = [max(0, min(65535, int(round(v)))) for v in stepped]
                tr = self.transport
                if hw and gap > LATCH_GAP_S:
                    self._unlatch_pending = True
                unlatch = hw and self._unlatch_pending

            n_sent = self._send_a_frame(tr, axes, proxy_tuning, epoch)
            with self.lock:
                if self.output_axes_u16 is before:  # A park or E-STOP replaces the list when it recenters
                    self.output_axes_u16 = stepped[:n_sent] + before[n_sent:]
                if n_sent:
                    self._last_slew_ts = self._clock()  # After the send: a stall must not buy the next frame a bigger step
                if n_sent < 6:
                    return False
                self._last_a_tx_ts = now_tx
            if unlatch:
                self._sleep(0.02)
                ok, _ = self.send_raw("P 0" if tr == "cdc" else "P0", quiet=True, require_epoch=epoch)
                with self.lock:
                    if ok and self._tx_epoch == epoch:
                        self._unlatch_pending = False
            return True

    # -- Interactive Motion (Pose, Raw Axes, Wave) --

    def set_pose(self, updates: dict[str, float], streaming: bool | None, stream_hz: float | None) -> None:
        with self.lock:
            if not (streaming is False and not updates and stream_hz is None):  # Stopping the stream is never refused
                if self.transport != "sim" and self.power_state in ("LIFTING", "PAUSED", "PARKING"):
                    raise PermissionError(f"Cannot modify pose while rig is {self.power_state} — wait for settle or park/resume first.")
                if self.transport != "sim" and not self.armed and self.power_state == "LIFTED":
                    raise PermissionError("Hardware is DISARMED while lifted — park or arm before changing pose.")
            if streaming:
                self.require_motion_armed("Continuous Streaming")
                if self.power_state != "LIFTED":
                    raise ValueError("Rig must be LIFTED (P3 complete) before enabling streaming.")
            if updates or streaming:
                self._refuse_during_proxy_forward("Pose")
            if streaming is not None:
                self.streaming = streaming
            if stream_hz is not None:
                self.stream_hz = stream_hz
            if updates:
                self.pose.update(updates)
                self.wave["mode"] = "off"
                self.axis_override = False
        self.broadcast_state()

    def set_axes(self, axes_u16: list[int]) -> None:
        with self.lock:
            self.require_bench_mode_if_hw("Direct Individual Axis Override")
            if self.transport != "sim" and self.power_state in ("LIFTING", "PAUSED", "PARKING"):
                raise PermissionError(f"Cannot modify raw axes while rig is {self.power_state}.")
            self._refuse_during_proxy_forward("Direct Individual Axis Override")
            self.wave["mode"] = "off"
            self.axis_override = True
            self.target_axes_u16 = axes_u16
        self.broadcast_state()

    def set_wave(self, mode: str, amplitude: float | None, freq_hz: float | None) -> None:
        if mode not in WAVE_MODES:
            raise ValueError(f"Unknown wave mode: {mode}")
        with self.lock:
            if mode != "off":
                self.require_motion_armed(f"Wave '{mode}'")
                if self.power_state != "LIFTED":
                    raise ValueError("Rig must be LIFTED (P3 complete) before starting a wave.")
                if mode == "axis_sweep":
                    self.require_bench_mode_if_hw("Axis 1-6 Sweep")
                self._refuse_during_proxy_forward(f"Wave '{mode}'")
            if amplitude is not None:
                self.wave["amplitude"] = amplitude
            if freq_hz is not None:
                self.wave["freq_hz"] = freq_hz
            if self.wave["mode"] != mode:
                self.wave.update(mode=mode, t0=self._clock(), phase=0.0)
        self.broadcast_state()

    # -- Tuning, Tactile, Bench Move & Console --

    def _require_travel_allowed_locked(self, updates: dict[str, int]) -> None:
        if self.transport == "sim" or updates.get("travel", self.tuning["travel"]) == self.tuning["travel"]:
            return
        never_commanded = self.power_state == "PARKED" or (self.startup_park_assumed and self.power_state == "ESTOPPED")
        if self.rig_raised() and (self.armed or not never_commanded):
            raise PermissionError(
                "Blocked Travel Scale change while elevated/descending: changing travel scale instantaneously steps "
                f"physical height! {self._raised_reason_locked()}."
            )

    def apply_tuning(self, updates: dict[str, int]) -> None:
        """Change tuning. While armed, G has to reach the rig first: a refusal or a failed send changes nothing."""
        try:
            with self.lock:
                if self.transport == "sim" or not self.armed:
                    self._require_travel_allowed_locked(updates)
                    self.tuning = {**self.tuning, **updates}
                    return
            with self._command("Tuning") as epoch:
                with self.lock:
                    self._refuse_if_stopped("Tuning", epoch)
                    self.require_motion_armed("Tuning")
                    self._require_travel_allowed_locked(updates)
                    staged = {**self.tuning, **updates}
                    tx_epoch = self._tx_epoch
                ok = self._send_tuning(staged, require_epoch=tx_epoch)
                with self.lock:
                    self._refuse_if_stopped("Tuning", epoch)
                    if not ok:
                        raise RuntimeError("Tuning TX failed, so nothing was changed. Check the link.")
                    self.tuning = staged
        finally:
            self.broadcast_state()

    def _tactile_reaches_rig_locked(self) -> bool:
        return self.transport != "sim" and self.armed and self.power_state == "LIFTED"

    def apply_tactile(self, updates: dict[str, Any]) -> bool:
        """Change tactile effects. They go out only while armed and LIFTED. Returns whether they did."""
        try:
            with self.lock:
                if not self._tactile_reaches_rig_locked():
                    self.tactile = {**self.tactile, **updates}
                    return False
            with self._command("Tactile") as epoch:
                with self.lock:
                    self._refuse_if_stopped("Tactile", epoch)
                    staged = {**self.tactile, **updates}
                    live = self._tactile_reaches_rig_locked()
                    tx_epoch = self._tx_epoch
                if live:
                    self._send_tactile(tactile_lines(staged), epoch, tx_epoch)
                with self.lock:
                    self._refuse_if_stopped("Tactile", epoch)
                    self.tactile = staged
                return live
        finally:
            self.broadcast_state()

    def _send_tactile(self, lines: list[str], epoch: int, tx_epoch: int) -> None:
        if self.transport == "udp":
            sent = self.send_udp_batch(lines, quiet=False, require_epoch=tx_epoch)
        else:
            sent = all(self.send_raw(ln, require_epoch=tx_epoch, require_stop_epoch=epoch)[0] for ln in lines)
        if not sent:
            self._refuse_if_stopped("Tactile", epoch)
            raise RuntimeError("Tactile TX failed. Check the link.")

    def bench_move(self, motor: Any, pos: Any, speed: Any) -> list[str]:
        line = validate_bench_move(motor, pos, speed)
        with self._command("Single-Motor x Move") as epoch:
            with self.lock:
                self._refuse_if_stopped("Single-Motor x Move", epoch)
                self.require_bench_mode_if_hw("Single-Motor x Move")
                if self.transport == "udp":
                    raise PermissionError("Blocked 'x' over UDP: broadcast 'x' would move 3 boards simultaneously! Switch to USB CDC.")
                self.require_rig_down_if_hw("Single-Motor x Move")
                self._bench_move_until = self._clock() + 10.0
                self._mark_crushed_locked()  # x overwrites vel_limit with its own speed until the next G
            return self._send_console_line(line, epoch)

    def _send_console_line(self, line: str, epoch: int) -> list[str]:
        ok, replies = self.send_raw(line, expect_reply=True, require_stop_epoch=epoch)
        self.broadcast_state()
        if not ok:
            self._refuse_if_stopped(line, epoch)
            raise RuntimeError(f"Command TX failed: {line}")
        return replies

    def console(self, text: str) -> list[str]:
        """Run one console command. What goes out is a canonical line rebuilt from parsed values, never the typed text."""
        if sum(bool(part.strip()) for part in _WIRE_EOL.split(text)) != 1:
            raise ValueError("Send exactly one command. CR, LF and '!' all end a line in the firmware (0x080219ee).")
        lines = split_wire_lines(text)
        if not lines:
            raise ValueError("Nothing to send: the command is a comment or its *checksum does not match")
        line = " ".join(_validate_ascii_line(lines[0]).split())
        if line in READONLY_QUERY_ALLOWLIST:
            with self._command(line) as epoch:
                self._refuse_if_stopped(line, epoch)
                return self._send_console_line(line, epoch)
        return self._run_mutating_console_line(line)

    def _run_mutating_console_line(self, line: str) -> list[str]:
        lead = line[0]
        with self.lock:
            self._refuse_console_lead_locked(line)
        if lead == "x":
            toks = line.split()
            if len(toks) != 4 or toks[0] != "x":
                raise ValueError("Expected: x <axis 0|1> <pos> <rpm>")
            return self.bench_move(*toks[1:])
        if lead == "G":
            self.apply_tuning(parse_console_tuning(line))
            return []
        if lead not in "TE":
            raise ValueError(f"Unknown console command: {line!r}")
        updates = parse_console_tactile(line)
        with self._command(line) as epoch:
            with self.lock:
                self._refuse_if_stopped(line, epoch)
                self.require_bench_mode_if_hw(line)
            replies = self._send_console_line(tactile_lines(updates)[0], epoch)
            with self.lock:
                self._refuse_if_stopped(line, epoch)
                self.tactile = {**self.tactile, **updates}
        return replies

    def _refuse_console_lead_locked(self, line: str) -> None:
        self.require_bench_mode_if_hw(f"Raw mutating command '{line}'")
        lead = line[0].upper()
        if lead == "P":
            raise PermissionError("Use the topbar Power buttons instead of raw 'P' commands so power state & lockout stay synced.")
        if lead == "A":
            raise PermissionError("Blocked raw 'A' command in console (bypasses power-state, slew-rate, and travel guards). Use Pose/Axis sliders.")
        if re.match(r"C\s*[1-6]\b", line):
            raise PermissionError("Blocked raw 'C 1'..'C 6': they rewrite board config or start calibration. Use tools/track_a_configure.py.")
        if line[0] == "x" and self.transport == "udp":
            raise PermissionError("Blocked raw 'x' over UDP: broadcast 'x' would affect 3 boards at once!")
        if line[0] in ("x", "G"):
            self.require_rig_down_if_hw(f"Raw '{line[0]}'")

    # -- Background Loop --

    def _advance_power_state_locked(self, now: float) -> bool:
        """Finish a lift or a descent whose time is up. Returns True when a lift just settled."""
        self.rig_raised()
        if self.power_state == "PARKING" and now >= self.live_rig_down_at:
            self.power_state = "PARKED"
            self.log_wire("SYS", "P2 Park descent complete -> PARKED")
        if self.power_state != "LIFTING" or now < self.lift_ready_at:
            return False
        if self.transport != "sim" and not self.armed:
            self.power_state = "PAUSED"  # Only after a Park that never got out: the lift went on, but nothing may move it
            self._hold_current_output_position()
            return False
        self.power_state = "LIFTED"
        self._unlatch_pending = True
        self.log_wire("SYS", "P3 Lift settling complete -> LIFTED (A 1..6 -> P0, then live motion)")
        return True

    def _watchdog_tripped_locked(self, now: float) -> bool:
        """Dead-man watchdog: covers armed hardware (PAUSED and bench moves included) and 36A calibration."""
        moving = self.transport != "sim" and self.armed and (
            self.power_state in ("LIFTING", "LIFTED", "PAUSED")
            or self.proxy_forward
            or self.wave["mode"] != "off"
            or self.streaming
            or now < self._bench_move_until
        )
        if not (moving or self.cal_status["running"]):
            return False
        return not self.subscribers or (now - self._last_heartbeat) > 2.5

    def _advance_wave_locked(self, now: float, dt: float) -> None:
        mode = self.wave["mode"]
        elapsed = now - self.wave["t0"]
        amp = max(0.0, min(1.0, self.wave["amplitude"])) * min(1.0, max(0.0, elapsed / 1.5))
        freq = max(0.05, min(1.0, self.wave["freq_hz"]))
        self.wave["phase"] = (self.wave["phase"] + 2.0 * math.pi * freq * dt) % (2.0 * math.pi)
        s, c = math.sin(self.wave["phase"]), math.cos(self.wave["phase"])
        self.axis_override = False
        if mode != "axis_sweep":
            self.pose = _wave_pose(mode, s, c, amp)
        elif self.transport == "sim" or self.detached_bench_mode:
            self.axis_override = True
            self.target_axes_u16 = [32767] * 6
            self.target_axes_u16[int(elapsed * 0.5) % 6] = int(32767 + s * 10000 * amp)
        else:
            self.wave["mode"] = "off"

    def _wants_a_frame_locked(self, proxy_owns_tx: bool) -> bool:
        if self.power_state != "LIFTED":
            return False
        if self.transport != "sim" and self.armed:
            return True  # Keepalives: 150 ms without an A frame latches the firmware's charge_pump
        if proxy_owns_tx:
            return False
        if self.streaming or self.wave["mode"] != "off":
            return True
        target = self.target_axes_u16 if self.axis_override else compute_ik(self.pose)["u16"]
        return self.transport == "sim" and any(abs(t - o) > 2.0 for t, o in zip(target, self.output_axes_u16))

    def _loop(self) -> None:
        last_tick = last_stream = self._clock()
        last_sse = 0.0
        while not self._stop_event.is_set():
            try:
                now = self._clock()
                dt_loop = max(0.0, min(0.1, now - last_tick))
                last_tick = now
                with self.lock:
                    lift_settled = self._advance_power_state_locked(now)
                    tripped = self._watchdog_tripped_locked(now)
                    proxy_owns_tx = self.proxy_running and self.proxy_forward
                    if not tripped and not proxy_owns_tx and self.wave["mode"] != "off" and self.power_state == "LIFTED":
                        self._advance_wave_locked(now, dt_loop)
                    should_stream = not tripped and self._wants_a_frame_locked(proxy_owns_tx)
                    interval = PROXY_HOLD_POLL_S if proxy_owns_tx else 1.0 / self.stream_hz

                if tripped:
                    self.log_wire("ERR", "DEAD-MAN WATCHDOG (>2.5s no browser heartbeat) -> E-STOP + DISARM!")
                    try:
                        self.power_command("estop")
                    except Exception as exc:
                        self.log_wire("ERR", f"Watchdog E-STOP error: {exc}")
                elif lift_settled:
                    self._step_slew_and_send(0.0)
                    last_stream = now
                elif not should_stream:
                    # Keep last_stream fresh while idle/proxying so first move after handoff never leaps!
                    last_stream = now
                elif (now - last_stream) >= interval:
                    self._step_slew_and_send(now - last_stream)
                    last_stream = now

                if (time.monotonic() - last_sse) >= 0.08:
                    self.broadcast_state()
                    last_sse = time.monotonic()

            except Exception as exc:
                self.log_wire("ERR", f"Worker loop exception: {exc} -> triggering safe disarm!")
                try:
                    self.power_command("estop")
                except Exception as stop_exc:
                    self.log_wire("ERR", f"Safe disarm failed: {stop_exc}")

            self._stop_event.wait(0.01)

    # -- FlyPT Mover UDP Relay Proxy (Isolated View-Only + Single-Writer Forwarding) --

    @staticmethod
    def _validate_proxy_bind(bind_host: Any, allow_source_ip: Any) -> tuple[str, str | None]:
        host = _validate_ipv4(str(bind_host or "127.0.0.1"), "bind_host")
        allowed = _validate_ipv4(str(allow_source_ip), "allow_source_ip") if allow_source_ip else None
        if host == "0.0.0.0":
            raise ValueError("bind_host 0.0.0.0 would accept packets from every network. Pick one local interface.")
        if ipaddress.IPv4Address(host).is_loopback:
            return host, allowed
        if allowed is None:
            raise ValueError(f"bind_host {host} is reachable from the network, so allow_source_ip is required")
        if host not in {i.get("ip") for i in discover_hardware().get("interfaces", [])}:
            raise ValueError(f"bind_host {host} is not an address of this machine")
        return host, allowed

    def _require_proxy_allowed_locked(self, port: int, forward: bool) -> None:
        if port == self.udp_port:
            raise ValueError(f"FlyPT proxy listen port ({port}) must differ from rig UDP target port ({self.udp_port}) to prevent broadcast feedback loops")
        if forward:
            self.require_motion_armed("FlyPT Live Proxy Forward")
            if self.transport == "cdc":
                raise ValueError("FlyPT UDP proxy live forwarding is only supported on UDP or SIM transport (not single-board CDC)")

    def start_proxy(self, listen_port: int, forward: bool, scale: float, bind_host: str | None = None,
                    allow_source_ip: str | None = None) -> dict[str, Any]:
        port = _finite_int(listen_port, 1024, 65535, "listen_port")
        sc_clean = _finite_float(scale, 0.1, 1.0, "scale")
        host, allowed = self._validate_proxy_bind(bind_host, allow_source_ip)
        with self.lock:
            self._require_proxy_allowed_locked(port, forward)

        gen = self._detach_proxy(reserve_port=port)
        sock: socket.socket | None = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            try:
                sock.bind((host, port))
            except OSError as exc:
                self.log_wire("ERR", f"FlyPT proxy bind {host}:{port} failed: {exc}")
                raise RuntimeError(f"FlyPT proxy bind {host}:{port} failed: {exc}") from exc
            sock.setblocking(False)
            run = ProxyRun(sock, allowed)
            run.thread = threading.Thread(target=self._serve_proxy, args=(run,), daemon=True)
            with self.lock:
                if self._proxy_gen != gen:
                    raise RuntimeError("Another FlyPT proxy change came first. Try again.")
                self._require_proxy_allowed_locked(port, forward)  # An E-STOP or switch may have landed since
                self._proxy_run = run
                self.proxy_listen_port, self.proxy_bind_host, self.proxy_allow_source_ip = port, host, allowed
                self.proxy_forward, self.proxy_scale = forward, sc_clean
                self.proxy_packets = self.proxy_dropped = 0
                self.proxy_running = True
                if forward:
                    self.wave["mode"] = "off"
                    self.streaming = False
                run.thread.start()
            sock = None
        finally:
            if sock is not None:
                sock.close()
                with self.lock:
                    if self._proxy_gen == gen:
                        self._reserved_proxy_port = None
            self.broadcast_state()
        self.log_wire("SYS", f"FlyPT UDP proxy listening on {host}:{port} ({'LIVE' if forward else 'VIEW-ONLY'})")
        return {"ok": True, **self.proxy_snapshot()}

    def _detach_proxy(self, reserve_port: int | None) -> int:
        """Stop the running proxy and wait for its thread. Returns the generation a new proxy has to match."""
        with self.lock:
            self._proxy_gen += 1
            gen, run = self._proxy_gen, self._proxy_run
            self._proxy_run = None
            self._reserved_proxy_port = reserve_port
            was_forwarding = self.proxy_running and self.proxy_forward
            self.proxy_running = False
            self.proxy_forward = False
            self.proxy_preview_axes_u16 = None
            if was_forwarding and self.power_state in ("LIFTED", "PAUSED"):
                self._hold_current_output_position()
        if run is not None:
            run.stop.set()
            if run.thread is not None:
                run.thread.join(timeout=1.0)
        return gen

    def stop_proxy(self) -> None:
        self._detach_proxy(reserve_port=None)

    def _serve_proxy(self, run: ProxyRun) -> None:
        last_pkt = self._clock()
        sent_tuning: str | None = None
        try:
            while not run.stop.is_set():
                if not select.select([run.sock], [], [], 0.1)[0]:
                    continue
                data, addr = run.sock.recvfrom(2048)
                if run.allow_source_ip and addr[0] != run.allow_source_ip:
                    with self.lock:
                        self.proxy_dropped += 1
                    continue
                now = self._clock()
                dt, last_pkt = max(0.0, min(0.2, now - last_pkt)), now
                sent_tuning = self._relay_proxy_packet(run, data.decode("ascii", "ignore").strip(), dt, sent_tuning)
        except Exception as exc:
            self.log_wire("ERR", f"FlyPT UDP proxy failed: {exc}")
        finally:
            run.sock.close()
            with self.lock:
                if self._proxy_run is run:
                    self._proxy_run = None
                    self._reserved_proxy_port = None
                    self.proxy_running = False
                    self.proxy_forward = False
                    self.proxy_preview_axes_u16 = None
            self.log_wire("SYS", "FlyPT UDP proxy stopped")

    def _relay_proxy_packet(self, run: ProxyRun, text: str, dt: float, sent_tuning: str | None) -> str | None:
        """Act on one FlyPT datagram. Returns the last G line that went out with a forwarded frame."""
        if not text:
            return sent_tuning
        packet = decode_proxy_packet(text)
        with self.lock:
            if self._proxy_run is not run:
                return sent_tuning
            self.proxy_packets += 1
            self.proxy_last_frame = text[:160]
            forwarding = self.proxy_forward and (self.transport == "sim" or (self.transport == "udp" and self.armed))
            park = packet.park and forwarding and (self.power_state != "PARKED" or self.startup_park_assumed)
            axes: list[int] | None = None
            if packet.axes is not None:
                axes = [max(0, min(65535, int(round(32767.0 + (v - 32767.0) * self.proxy_scale)))) for v in packet.axes]
                self.proxy_preview_axes_u16 = axes  # View-Only stops here and NEVER touches live targets
            tuning = self._tuning_line({**self.tuning, **{k: min(v, self.tuning[k]) for k, v in packet.gains.items()}})
            forward_axes = axes is not None and forwarding and self.power_state == "LIFTED"
        if packet.lift:
            self.log_wire("SYS", "Blocked remote P3 Lift from FlyPT proxy (click P3 Lift in GUI instead)")
        if park:
            try:
                self.power_command("park")
            except Exception as exc:
                self.log_wire("ERR", f"FlyPT Park failed: {exc}")
        elif forward_axes:
            changed = tuning if tuning != sent_tuning else None
            if self._step_slew_and_send(dt, proxy_axes=axes, proxy_tuning=changed):
                return tuning
        return sent_tuning

    # -- Fibre Spin Monitor & 36A Calibration --

    @staticmethod
    def _require_fibre_target(board: str, axis: str) -> None:
        if board not in EXPECTED_BOARD_SERIALS:
            raise ValueError(f"Invalid board: {board}")
        if axis not in ("axis0", "axis1"):
            raise ValueError(f"Invalid axis: {axis}")
        if not LEGACY_PY.exists():
            raise RuntimeError(f"Legacy ODrive 0.4.12 venv not found at {LEGACY_PY}")
        _refuse_real_fibre()

    def _refuse_during_calibration_locked(self, action_name: str) -> None:
        if self.cal_status["running"]:
            raise PermissionError(f"Cannot start {action_name} while 36A Fibre calibration is running")

    def start_spin_monitor(self, board: str = "56", axis: str = "axis1") -> dict[str, Any]:
        self._require_fibre_target(board, axis)
        with self.lock:
            self._refuse_during_calibration_locked("Spin Monitor")
        self.stop_spin_monitor()
        if self.transport == "cdc":
            self.configure_transport("sim")

        with self.lock, self._proc_lock:
            self._refuse_during_calibration_locked("Spin Monitor")
            if self._stop_event.is_set() or self._spin_proc is not None:
                raise PermissionError("Spin Monitor start refused: another start or a shutdown came first.")
            proc = _popen_fibre(_spin_script(board, axis))
            self._spin_proc = proc
            self.spin_board = board
            self.spin_axis = axis
            self.spin_data = {"status": "connecting"}
            self.spin_running = True
        threading.Thread(target=self._read_spin, args=(proc,), daemon=True).start()
        return {"ok": True, "running": True}

    def _read_spin(self, proc: subprocess.Popen) -> None:
        last_err = ""
        for line in map(str.strip, proc.stdout or ()):
            try:
                data = _finite_or_none(json.loads(line)) if line else None
            except ValueError:
                data = None
            if not isinstance(data, dict):
                last_err = line[-240:] or last_err
                continue
            with self.lock:
                if self._spin_proc is proc:
                    self.spin_data = data
        proc.wait()
        with self.lock, self._proc_lock:
            if self._spin_proc is not proc:
                return
            self._spin_proc = None
            self.spin_running = False
            if last_err:
                self.spin_data = {"status": "error", "error": last_err}

    def stop_spin_monitor(self) -> None:
        with self.lock, self._proc_lock:
            proc, self._spin_proc = self._spin_proc, None
            self.spin_running = False
        _stop_process(proc, 2.0)

    def run_axis_calibration(self, board: str, axis: str, enable_startup: bool, confirmed_safe: bool) -> dict[str, Any]:
        if not confirmed_safe:
            raise ValueError("Safety confirmation required (actuator must be detached, horizontal, extended >= 10 cm)")
        self._require_fibre_target(board, axis)

        # Reserve the calibration slot and disarm every hardware transport in one step
        with self._command("Calibration") as epoch, self.lock:
            self._refuse_if_stopped("Calibration", epoch)
            self._require_calibration_allowed_locked()
            if self.cal_status["running"]:
                raise RuntimeError("Calibration already in progress")
            self._tx_epoch += 1
            self.armed = False
            self._stop_motion_sources_locked()
            status: dict[str, Any] = {"running": True, "log": ["Preparing bench calibration..."], "result": None}
            self.cal_status = status
            self._last_heartbeat = self._clock()
            start_gen = self._cal_gen

        try:
            self.stop_spin_monitor()
            self._release_cdc_for_fibre(epoch)
            proc = self._launch_calibration(board, axis, enable_startup, epoch, start_gen)
        except Exception:
            with self.lock:
                status["running"] = False
            raise
        threading.Thread(target=self._read_calibration, args=(proc, status), daemon=True).start()
        return {"ok": True, "started": True}

    def _require_calibration_allowed_locked(self) -> None:
        if not self.detached_bench_mode:
            raise PermissionError(
                "Blocked Calibration: Enable 'Detached Bench Mode' (Tab 1) first — calibration spins the motor shaft at 36A!"
            )
        if self.power_state in ("LIFTING", "LIFTED", "PAUSED", "PARKING"):
            raise PermissionError("Blocked Calibration: Wait until rig is fully PARKED before calibrating over USB Fibre.")
        self._require_rig_down("Calibration")

    def _release_cdc_for_fibre(self, epoch: int) -> None:
        """Close the CDC handle, leaving detached_bench_mode as it is so an E-STOP that cleared it still counts."""
        with self._command_lock, self._io_lock, self.lock:
            self._refuse_if_stopped("Calibration", epoch)  # The E-STOP still needs the CDC handle
            if self.transport != "cdc":
                return
            closers = self._install_link_locked(NewLink("sim", self.udp_target_ip, self.udp_port, self.udp_bind_ip, self.cdc_port))
        for closer in closers:
            _close_quietly(closer)

    def _launch_calibration(self, board: str, axis: str, enable_startup: bool, epoch: int, start_gen: int) -> subprocess.Popen:
        """Check every interlock again right before Popen, so an E-STOP during setup cannot be bypassed."""
        with self.lock, self._proc_lock:
            self._refuse_if_stopped("Calibration", epoch)
            self._require_calibration_allowed_locked()
            if self._cal_gen != start_gen:
                raise PermissionError("Calibration aborted before launch")
            proc = _popen_fibre(_calibration_script(board, axis, enable_startup))
            self._cal_proc, self._cal_board, self._cal_axis = proc, board, axis
            self._last_heartbeat = self._clock()
        return proc

    def _read_calibration(self, proc: subprocess.Popen, status: dict[str, Any]) -> None:
        """Follow one run. It writes only that run's own status, never that of a run started after an abort."""
        result: dict[str, Any] = {"ok": False}
        for line in map(str.rstrip, proc.stdout or ()):
            if not line.startswith("RESULT:"):
                self._append_cal_log(status, line)
                continue
            try:
                result = _finite_or_none(json.loads(line[7:]))
            except ValueError:
                self._append_cal_log(status, f"Unreadable result line: {line[7:200]}")
        exit_code = proc.wait()
        if exit_code != 0:
            result = {"ok": False, "exit_code": exit_code}
        with self.lock, self._proc_lock:
            if self._cal_proc is proc:
                self._cal_proc = self._cal_board = self._cal_axis = None
            if status["result"] is None:
                status["result"] = result
            status["running"] = False

    def shutdown(self) -> None:
        with self.lock:
            self._stop_event.set()  # Refuses every queued command except Disarm and E-STOP
            self._tx_epoch += 1
            self.armed = False
            self._stop_motion_sources_locked()
        if self._worker.is_alive():
            self._worker.join(timeout=1.0)
        self.stop_proxy()
        self._kill_fibre_procs()
        try:
            with self._command("Shutdown park") as epoch:
                raised = self.transport != "sim" and self.power_state in ("LIFTING", "LIFTED", "PAUSED")
                if raised and self._send_park_frames(epoch) < 2:
                    print("SHUTDOWN PARK TX FAILED — HIT PHYSICAL AC CUTOFF!", file=sys.stderr, flush=True)
        except PermissionError as exc:
            self.log_wire("SYS", str(exc))
        deadline = time.monotonic() + 5.0
        while not self._close_handles(force=time.monotonic() > deadline):
            time.sleep(0.02)

    def _close_handles(self, force: bool) -> bool:
        """Close both links between commands. Returns False while an E-STOP still needs them, unless forced."""
        with self._command_lock, self._io_lock, self.lock:
            if self._estops_running and not force:
                return False
            closers = [self.udp_sock.close if self.udp_sock else None, self._cdc_close]
            self.udp_sock = self.cdc_fd = self._cdc_close = None
        for closer in closers:
            _close_quietly(closer)
        return True


# ---------------------------------------------------------------------------
# Hardware Discovery Helper
# ---------------------------------------------------------------------------

def discover_hardware() -> dict[str, Any]:
    ifaces: list[dict[str, str]] = []
    try:
        out = subprocess.check_output(["ifconfig"], text=True, stderr=subprocess.DEVNULL, timeout=3)
    except (OSError, subprocess.SubprocessError):
        out = ""
    cur_if = ""
    for ln in out.splitlines():
        if not ln.startswith(("\t", " ")) and ":" in ln:
            cur_if = ln.split(":")[0]
            continue
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)(?:.*netmask\s+(\S+))?", ln)
        if m is None or not cur_if or m[1] == "127.0.0.1":
            continue
        ifaces.append({"iface": cur_if, "ip": m[1], **_network_of(m[1], m[2])})
    return {
        "cdc_ports": sorted(glob.glob("/dev/cu.usbmodem*")),
        "interfaces": ifaces,
        "legacy_odrive_available": LEGACY_PY.exists(),
    }


def _network_of(ip: str, netmask: str | None) -> dict[str, str]:
    """ifconfig prints 0xffffff00 on macOS and 255.255.255.0 on Linux."""
    if netmask is None:
        return {}
    try:
        mask = str(ipaddress.IPv4Address(int(netmask, 16))) if netmask.startswith("0x") else netmask
        return {"network": str(ipaddress.IPv4Network(f"{ip}/{mask}", strict=False))}
    except ValueError:
        return {}


RIG = RigController()


def _optional_str(body: dict[str, Any], key: str) -> str | None:
    val = body.get(key)
    if val is not None and not isinstance(val, str):
        raise ValueError(f"{key} must be a string")
    return val


def _required_str(body: dict[str, Any], key: str) -> str:
    val = _optional_str(body, key)
    if val is None:
        raise ValueError(f"Missing required field: {key}")
    return val


def _optional_float(body: dict[str, Any], key: str, lo: float, hi: float) -> float | None:
    return _finite_float(body[key], lo, hi, key) if key in body else None


def _api_heartbeat(_body: dict[str, Any]) -> dict[str, Any]:
    RIG.heartbeat()
    return {"ok": True}


def _api_transport(body: dict[str, Any]) -> dict[str, Any]:
    return RIG.configure_transport(
        mode=_required_str(body, "mode"),
        udp_ip=_optional_str(body, "udp_target_ip"),
        udp_port=body.get("udp_port"),
        udp_bind_ip=_optional_str(body, "udp_bind_ip"),
        cdc_port=_optional_str(body, "cdc_port"),
    )


def _api_safety(body: dict[str, Any]) -> dict[str, Any]:
    return RIG.set_safety(
        armed=body.get("armed"),
        detached_bench_mode=body.get("detached_bench_mode"),
        max_slew=body.get("max_slew_u16_per_sec"),
        confirm_parked=body.get("confirm_parked"),
    )


def _api_power(body: dict[str, Any]) -> dict[str, Any]:
    return RIG.power_command(_required_str(body, "action"))


def _api_pose(body: dict[str, Any]) -> dict[str, Any]:
    updates = {k: _finite_float(body[k], lo, hi, k) for k, (lo, hi) in POSE_LIMITS.items() if k in body}
    streaming = _strict_bool(body, "streaming") if "streaming" in body else None
    RIG.set_pose(updates, streaming, _optional_float(body, "stream_hz", 15.0, 60.0))
    return {"ok": True}


def _api_axes(body: dict[str, Any]) -> dict[str, Any]:
    vals = body.get("axes_u16")
    if not isinstance(vals, list) or len(vals) != 6:
        raise ValueError("axes_u16 must be a list of exactly 6 integers (0..65535)")
    RIG.set_axes([_finite_int(v, 0, 65535, f"axis[{i}]") for i, v in enumerate(vals)])
    return {"ok": True}


def _api_tuning(body: dict[str, Any]) -> dict[str, Any]:
    RIG.apply_tuning({k: _finite_int(body[k], lo, hi, k) for k, (lo, hi) in TUNING_RANGES.items() if k in body})
    return {"ok": True}


def _api_tactile(body: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "sent": RIG.apply_tactile(validate_tactile(body))}


def _api_test_move(body: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "replies": RIG.bench_move(body.get("motor", 0), body.get("pos", 0.0), body.get("speed", 500.0))}


def _api_wave(body: dict[str, Any]) -> dict[str, Any]:
    RIG.set_wave(
        _optional_str(body, "mode") or "off",
        _optional_float(body, "amplitude", 0.05, 1.0),
        _optional_float(body, "freq_hz", 0.05, 1.0),
    )
    return {"ok": True}


def _api_query(body: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "replies": RIG.console(_required_str(body, "cmd"))}


def _api_proxy(body: dict[str, Any]) -> dict[str, Any]:
    enabled, forward = _strict_bool(body, "enabled"), _strict_bool(body, "forward")
    if enabled:
        return RIG.start_proxy(
            listen_port=body.get("listen_port", 20109),
            forward=forward,
            scale=body.get("scale", 0.5),
            bind_host=_optional_str(body, "bind_host"),
            allow_source_ip=_optional_str(body, "allow_source_ip"),
        )
    RIG.stop_proxy()
    RIG.broadcast_state()
    return {"ok": True, **RIG.proxy_snapshot()}


def _api_calibration_spin(body: dict[str, Any]) -> dict[str, Any]:
    if _strict_bool(body, "enabled"):
        return RIG.start_spin_monitor(board=str(body.get("board", "56")), axis=str(body.get("axis", "axis1")))
    RIG.stop_spin_monitor()
    RIG.broadcast_state()
    return {"ok": True, "running": False}


def _api_calibration_run(body: dict[str, Any]) -> dict[str, Any]:
    return RIG.run_axis_calibration(
        board=str(body.get("board", "56")),
        axis=str(body.get("axis", "axis1")),
        enable_startup=_strict_bool(body, "enable_startup"),
        confirmed_safe=_strict_bool(body, "confirmed_safe"),
    )


POST_ROUTES: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "/api/heartbeat": _api_heartbeat,
    "/api/transport": _api_transport,
    "/api/safety": _api_safety,
    "/api/power": _api_power,
    "/api/pose": _api_pose,
    "/api/axes": _api_axes,
    "/api/tuning": _api_tuning,
    "/api/tactile": _api_tactile,
    "/api/test_move": _api_test_move,
    "/api/wave": _api_wave,
    "/api/query": _api_query,
    "/api/proxy": _api_proxy,
    "/api/calibration/spin": _api_calibration_spin,
    "/api/calibration/run": _api_calibration_run,
}

GET_ROUTES: dict[str, Callable[[], dict[str, Any]]] = {
    "/api/state": lambda: RIG.get_snapshot(),
    "/api/discover": lambda: discover_hardware(),
    "/api/proxy": lambda: {"ok": True, **RIG.proxy_snapshot()},
}


ALLOWED_HOSTS: set[str] = set()
ALLOWED_ORIGINS: set[str] = set()
ALLOW_REMOTE_UNSAFE = False


def _error_status(path: str, exc: Exception) -> int:
    if isinstance(exc, PermissionError):
        return 403
    if isinstance(exc, BodyTooLarge):
        return 413
    return 500 if path == "/api/power" and isinstance(exc, RuntimeError) else 400


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(5.0)

    def end_headers(self) -> None:
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def _header(self, name: str) -> str:
        return (self.headers.get(name) or "").strip().lower()

    def _refusal(self, is_post: bool) -> tuple[int, str] | None:
        """--allow-remote-unsafe lifts only the Host check: a page on another origin must never drive the rig."""
        host, origin = self._header("Host"), self._header("Origin")
        if not ALLOW_REMOTE_UNSAFE and ALLOWED_HOSTS and host not in ALLOWED_HOSTS:
            return 403, f"Forbidden Host header: {host}"
        if origin and ALLOWED_ORIGINS and origin not in ALLOWED_ORIGINS:
            return 403, f"Forbidden cross-origin request: {origin}"
        if self._header("Sec-Fetch-Site") == "cross-site":
            return 403, "Forbidden cross-site request"
        if is_post and self._header("Transfer-Encoding"):
            return 411, "Transfer-Encoding not supported"
        if is_post and not self._header("Content-Type").startswith("application/json"):
            return 415, "Content-Type must be application/json"
        return None

    def _has_valid_token(self) -> bool:
        tok = (self.headers.get("X-Dragonfly-Token") or "").strip()
        return secrets.compare_digest(tok.encode("utf-8", "replace"), SESSION_TOKEN.encode())

    def _send_body(self, raw: bytes, ctype: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except OSError:
            pass  # The browser went away

    def _send_json(self, obj: Any, status: int = 200) -> None:
        self._send_body(json.dumps(obj, allow_nan=False).encode("utf-8"), "application/json", status)

    def _send_failure(self, status: int, error: str, critical: bool = False) -> None:
        self._send_json({"ok": False, "error": error, **({"critical_stop_failure": True} if critical else {})}, status)

    def _read_json(self) -> dict[str, Any]:
        n = int(self.headers.get("Content-Length", "0").strip())
        if n < 0:
            raise ValueError("Content-Length must not be negative")
        if n > MAX_POST_BYTES:
            raise BodyTooLarge(f"Request body exceeds {MAX_POST_BYTES} bytes")
        if n == 0:
            return {}
        data = json.loads(self.rfile.read(n).decode("utf-8"), parse_constant=_reject_nonfinite)
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:
        refusal = self._refusal(is_post=False)
        if refusal:
            self._send_failure(*refusal)
            return
        path = urlparse(self.path).path
        if path in GET_ROUTES:
            self._send_json(GET_ROUTES[path]())
        elif path == "/api/events":
            self._serve_events()
        else:
            self._serve_static("index.html" if path in ("/", "") else path.lstrip("/"))

    def _serve_events(self) -> None:
        q: queue.Queue = queue.Queue(maxsize=4)
        with RIG.lock:
            too_many = len(RIG.subscribers) >= 16
            if not too_many:
                RIG.subscribers.append(q)
        if too_many:
            self._send_failure(429, "Too many SSE subscribers")
            return
        try:
            self._stream_events(q)
        except OSError:
            pass  # The browser went away, or took longer than SSE_WRITE_TIMEOUT_S to accept an event
        finally:
            with RIG.lock:
                if q in RIG.subscribers:
                    RIG.subscribers.remove(q)

    def _stream_events(self, q: queue.Queue) -> None:
        self.connection.settimeout(SSE_WRITE_TIMEOUT_S)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        event = _sse_event(RIG.get_snapshot())
        while not RIG._stop_event.is_set():
            self.wfile.write(event)
            self.wfile.flush()
            try:
                event = q.get(timeout=2.0)
            except queue.Empty:
                event = b": keepalive\n\n"

    def _serve_static(self, rel: str) -> None:
        # Strict static allowlist (blocks GET /server.py and __pycache__)
        target = (GUI_DIR / rel).resolve()
        if rel not in STATIC_ALLOWLIST or not target.is_relative_to(GUI_DIR) or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        mime = {".html": "text/html", ".css": "text/css", ".js": "application/javascript"}[target.suffix.lower()]
        data = target.read_bytes()
        if rel == "index.html":
            meta = f'  <meta name="df-token" content="{SESSION_TOKEN}">\n</head>'
            data = data.replace(b"</head>", meta.encode("utf-8"), 1)
        self._send_body(data, f"{mime}; charset=utf-8")

    def do_POST(self) -> None:
        refusal = self._refusal(is_post=True)
        if refusal:
            self._send_failure(*refusal)
            return
        path = urlparse(self.path).path
        try:
            body = self._read_json()
            # Fail-safe halt exception: local JSON E-STOP / Park is ALWAYS allowed even if an old tab has a stale token!
            is_failsafe_halt = path == "/api/power" and body.get("action") in ("estop", "park")
            if not is_failsafe_halt and not self._has_valid_token():
                self._send_failure(403, "Session token expired — refresh browser page")
            elif path not in POST_ROUTES:
                self._send_failure(404, f"Unknown endpoint {path}")
            else:
                self._send_json(POST_ROUTES[path](body))
        except Exception as exc:
            self._send_failure(_error_status(path, exc), str(exc), critical=isinstance(exc, CriticalStopFailure))


def _allow_local_urls(host: str, port: int) -> None:
    names = {"127.0.0.1", "localhost", "::1", host}
    if host in ("0.0.0.0", "::"):
        names |= {i["ip"] for i in discover_hardware()["interfaces"]}
    for name in names:
        netloc = f"[{name}]" if ":" in name else name.lower()
        for suffix in (f":{port}", "") if port == 80 else (f":{port}",):
            ALLOWED_HOSTS.add(netloc + suffix)
            ALLOWED_ORIGINS.add(f"http://{netloc}{suffix}")


def main() -> int:
    global ALLOW_REMOTE_UNSAFE
    ap = argparse.ArgumentParser(description="Dragonfly Mission Control web server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--allow-remote-unsafe", action="store_true",
                    help="Allow binding outside localhost (NOT recommended for live rig control)")
    args = ap.parse_args()

    if args.host not in ("127.0.0.1", "localhost", "::1") and not args.allow_remote_unsafe:
        print("Refusing to bind outside localhost without --allow-remote-unsafe!")
        return 2
    ALLOW_REMOTE_UNSAFE = bool(args.allow_remote_unsafe)
    _allow_local_urls(args.host, args.port)

    server_cls = QuietThreadingHTTPServer
    if ":" in args.host:
        class QuietIPv6Server(QuietThreadingHTTPServer):
            address_family = socket.AF_INET6
        server_cls = QuietIPv6Server

    server = server_cls((args.host, args.port), Handler)
    shutting_down = threading.Event()

    def _sig(_signum: int, _frame: Any) -> None:
        if not shutting_down.is_set():
            shutting_down.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    print(f"Dragonfly Mission Control running at http://{args.host}:{args.port}")
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        print("\nShutting down Dragonfly Mission Control safely...")
        RIG.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
