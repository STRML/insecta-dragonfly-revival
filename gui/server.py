#!/usr/bin/env python3
"""
Dragonfly Mission Control — Round-3 Adversarial-Hardened Local Web GUI Backend
for the Insecta Tech Dragonfly 6-DOF Stewart Platform.

Enforced backend safety & security invariants:
  1. CSRF / DNS-rebinding / HTTP hardening: per-boot X-Dragonfly-Token (with fail-safe local-only
     bypass ONLY for E-STOP / Park when Host + Origin + application/json pass), static allowlist
     (blocks /server.py), Transfer-Encoding rejection, 64 KB cap, 5 s non-SSE socket timeout.
  2. Strict finite-number & IPv4 validation: rejects NaN/Infinity/booleans/control chars everywhere;
     validates UDP IPs with ipaddress.IPv4Address (zero DNS stalls under I/O lock).
  3. Monotonic TX epoch (`_tx_epoch`): checked inside `_io_lock` before every motion write so zero
     trailing A-frames can ever transmit after E-STOP, Park, Disarm, or Shutdown.
  4. Travel-scale launch guard: blocks changing `tuning.travel` while lifted/lifting/paused on real
     hardware (prevents un-slewed +154 mm vertical step jumps).
  5. Separate `proxy_preview_axes_u16` for FlyPT View-Only mode (never touches `axis_override` or
     live output) + single writer when `proxy_forward=True` + gain floor >= 10 (prevents gain=0 drop).
  6. Correct arm/bench hold-position semantics: re-arming or unchecking Detached Bench Mode while
     lifted holds current `output_axes_u16` cleanly instead of snapping to stale `pose`.
  7. P3 Lift 10 s settle lockout cannot be bypassed via Freeze -> Resume; P0 Resume forbidden from
     PARKED/ESTOPPED; Pose edits forbidden while PAUSED; UDP uses native USR-TCP232-T2 UART4 framing
     (`G 0 100 ...`, atomic 6-line `A 1..6`, `A -> 20ms -> P0` unlatch) pinned via macOS IP_BOUND_IF.
  8. Fibre calibration guarded by Detached Bench Mode + parked rig + sibling-axis IDLE check +
     serial-pinned E-STOP abort + launch-race generation lock + Dead-Man Watchdog coverage.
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
import termios
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
GUI_DIR = Path(__file__).resolve().parent
LEGACY_PY = Path.home() / ".cache/insecta/odrive04-venv/bin/python3.11"

STATIC_ALLOWLIST = {"index.html", "app.js", "styles.css"}
READONLY_QUERY_ALLOWLIST = {"c8", "C 8 0", "C 8 1", "C 7 0", "C 7 1"}
EXPECTED_BOARD_SERIALS = {
    "12": 0x0000205135853056,
    "34": 0x0000207C35853056,
    "56": 0x0000207835843056,
}

SESSION_TOKEN = secrets.token_urlsafe(32)

PARK_DESCENT_S = 11.5  # P 2 from 140,000 counts takes ~11.2 s
PARK_CRAWL_S = 80.0  # same descent while P 1 still has vel_limit crushed to ~1980 counts/s
LATCH_GAP_S = 0.12  # firmware latches hold_zero after 150 ms without an A frame
PROXY_HOLD_AFTER_S = 0.08  # FlyPT silence before keepalives start; longer than one frame at 15 Hz
PROXY_HOLD_POLL_S = 0.02
MAX_POST_BYTES = 65536


# ---------------------------------------------------------------------------
# Strict Validation Helpers
# ---------------------------------------------------------------------------

def _reject_nonfinite(val: str) -> Any:
    raise ValueError(f"Non-finite JSON constant rejected: {val}")


def _finite_float(val: Any, lo: float, hi: float, name: str = "value") -> float:
    if isinstance(val, bool):
        raise ValueError(f"Invalid boolean for {name}")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"Non-finite value for {name}: {val}")
    return max(lo, min(hi, f))


def _finite_int(val: Any, lo: int, hi: int, name: str = "value") -> int:
    if isinstance(val, bool):
        raise ValueError(f"Invalid boolean for {name}")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"Non-finite value for {name}: {val}")
    return max(lo, min(hi, int(round(f))))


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


# ---------------------------------------------------------------------------
# Exact 6-DOF Stewart Platform Inverse Kinematics (Base.png + Platform.png)
# +X = Right, +Y = Forward (Dash / Power Socket), +Z = Up
# Unified Track A trav_upper_lim = 140,000 counts -> 512.70 mm full stroke
# ---------------------------------------------------------------------------

def _ring_geometry(long_span: float, short_span: float) -> tuple[float, float]:
    ratio = short_span / max(long_span, 1.0)
    s60 = math.sin(math.radians(60.0))
    c60 = math.cos(math.radians(60.0))
    alpha = math.atan2(ratio * s60, 1.0 + ratio * c60)
    radius = short_span / (2.0 * math.sin(alpha))
    return radius, alpha


def _pt_deg(radius: float, deg: float) -> tuple[float, float, float]:
    rad = math.radians(deg)
    return (radius * math.cos(rad), radius * math.sin(rad), 0.0)


def _build_dragonfly_anchors() -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    rb, a_rad = _ring_geometry(1030.0, 125.0)
    rp, b_rad = _ring_geometry(1030.0, 125.0)
    a = math.degrees(a_rad)
    b = math.degrees(b_rad)

    base = [
        _pt_deg(rb, 90.0 + a),    # Axis 1: Front-Left (Power Socket arm)
        _pt_deg(rb, 90.0 - a),    # Axis 2: Front-Right (Power Socket arm)
        _pt_deg(rb, -30.0 + a),   # Axis 3: Rear-Right arm (front side)
        _pt_deg(rb, -30.0 - a),   # Axis 4: Rear-Right arm (rear side)
        _pt_deg(rb, -150.0 + a),  # Axis 5: Rear-Left arm (rear side)
        _pt_deg(rb, -150.0 - a),  # Axis 6: Rear-Left arm (front side)
    ]
    plat = [
        _pt_deg(rp, 150.0 - b),   # Axis 1: Front-Left wing (front side)
        _pt_deg(rp, 30.0 + b),    # Axis 2: Front-Right wing (front side)
        _pt_deg(rp, 30.0 - b),    # Axis 3: Front-Right wing (rear side)
        _pt_deg(rp, -90.0 + b),   # Axis 4: Rear tail (right side)
        _pt_deg(rp, -90.0 - b),   # Axis 5: Rear tail (left side)
        _pt_deg(rp, 150.0 + b),   # Axis 6: Front-Left wing (rear side)
    ]
    return base, plat


BASE_PTS, PLAT_PTS = _build_dragonfly_anchors()
NOMINAL_LENGTH = 1025.0
FULL_STROKE_MM = (140000.0 / 4096.0) * 15.0  # 512.695 mm
HALF_STROKE_MM = FULL_STROKE_MM * 0.5        # 256.348 mm
MIN_ELEVATION_DEG = 30.0


def _nominal_z() -> float:
    dx = PLAT_PTS[0][0] - BASE_PTS[0][0]
    dy = PLAT_PTS[0][1] - BASE_PTS[0][1]
    return math.sqrt(max(100.0, NOMINAL_LENGTH * NOMINAL_LENGTH - (dx * dx + dy * dy)))


NOMINAL_Z = _nominal_z()

POSE_LIMITS = {
    "surge": (-100.0, 100.0),
    "sway": (-100.0, 100.0),
    "heave": (-120.0, 120.0),
    "roll": (-14.0, 14.0),
    "pitch": (-14.0, 14.0),
    "yaw": (-16.0, 16.0),
}


def _eval_ik_raw(tx: float, ty: float, tz: float, roll_deg: float, pitch_deg: float, yaw_deg: float) -> tuple[list[float], list[float], list[list[float]], bool]:
    rx = math.radians(pitch_deg)
    ry = math.radians(roll_deg)
    rz = math.radians(yaw_deg)

    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)

    r00 = cz * cy
    r01 = cz * sy * sx - sz * cx
    r02 = cz * sy * cx + sz * sx
    r10 = sz * cy
    r11 = sz * sy * sx + cz * cx
    r12 = sz * sy * cx - cz * sx
    r20 = -sy
    r21 = cy * sx
    r22 = cy * cx

    lengths_mm: list[float] = []
    norms: list[float] = []
    plat_world: list[list[float]] = []
    valid = True
    sin_min_elev = math.sin(math.radians(MIN_ELEVATION_DEG))

    for i in range(6):
        px, py, pz = PLAT_PTS[i]
        wx = r00 * px + r01 * py + r02 * pz + tx
        wy = r10 * px + r11 * py + r12 * pz + ty
        wz = r20 * px + r21 * py + r22 * pz + NOMINAL_Z + tz
        plat_world.append([round(wx, 2), round(wy, 2), round(wz, 2)])

        bx, by, bz = BASE_PTS[i]
        dx, dy, dz = wx - bx, wy - by, wz - bz
        length = math.sqrt(dx * dx + dy * dy + dz * dz)
        delta = length - NOMINAL_LENGTH
        norm = (delta + HALF_STROKE_MM) / (2.0 * HALF_STROKE_MM)
        if norm < 0.05 or norm > 0.95 or length < 1.0 or (dz / length) < sin_min_elev:
            valid = False
        lengths_mm.append(round(length, 2))
        norms.append(norm)

    return lengths_mm, norms, plat_world, valid


def compute_ik(pose: dict[str, float]) -> dict[str, Any]:
    tx = _finite_float(pose.get("sway", 0.0), *POSE_LIMITS["sway"], "sway")
    ty = _finite_float(pose.get("surge", 0.0), *POSE_LIMITS["surge"], "surge")
    tz = _finite_float(pose.get("heave", 0.0), *POSE_LIMITS["heave"], "heave")
    roll = _finite_float(pose.get("roll", 0.0), *POSE_LIMITS["roll"], "roll")
    pitch = _finite_float(pose.get("pitch", 0.0), *POSE_LIMITS["pitch"], "pitch")
    yaw = _finite_float(pose.get("yaw", 0.0), *POSE_LIMITS["yaw"], "yaw")

    lengths_mm, norms, plat_world, valid = _eval_ik_raw(tx, ty, tz, roll, pitch, yaw)
    clamped = False
    if not valid:
        clamped = True
        lo, hi = 0.0, 1.0
        best = _eval_ik_raw(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        for _ in range(14):
            mid = 0.5 * (lo + hi)
            cand = _eval_ik_raw(tx * mid, ty * mid, tz * mid, roll * mid, pitch * mid, yaw * mid)
            if cand[3]:
                best = cand
                lo = mid
            else:
                hi = mid
        lengths_mm, norms, plat_world, _ = best

    u16_targets = [max(0, min(65535, int(round(max(0.0, min(1.0, n)) * 65535.0)))) for n in norms]
    return {
        "lengths_mm": lengths_mm,
        "u16": u16_targets,
        "plat_world": plat_world,
        "base_world": [[round(x, 2), round(y, 2), round(z, 2)] for x, y, z in BASE_PTS],
        "clamped": clamped,
    }


# ---------------------------------------------------------------------------
# Protocol Parsers (Insecta 0.4.8-dev D1 T999 / T1000 / T1001 / T1010)
# ---------------------------------------------------------------------------

DRIVE_ID_DECODE = {0: 120, 1: 121, 2: 122, 3: 1, 4: 2, 5: 3, 6: 4, 7: 5, 8: 6}


def parse_insecta_reply(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line.startswith("D1 "):
        return None
    parts = line.split()
    if len(parts) < 4:
        return None
    tag = parts[1]
    if tag == "T999" and len(parts) >= 4:
        try:
            sn = int(parts[3].split(".", 1)[0])
            if sn < 0:
                return None
            return {"type": "serial", "serial_dec": sn, "serial_hex": f"0x{sn:016x}"}
        except (ValueError, OverflowError):
            return None
    if tag == "T1001" and len(parts) >= 17:
        try:
            vals = parts[3:17]
            did_idx = int(vals[12])
            did = DRIVE_ID_DECODE.get(did_idx, did_idx)
            warnings: list[str] = []
            if int(vals[0]) != 4:
                warnings.append(f"pole_pairs={vals[0]} (expected 4)")
            if int(vals[1]) != 4096:
                warnings.append(f"cpr={vals[1]} (expected 4096)")
            if int(vals[5]) != 15:
                warnings.append(f"pitch_mm={vals[5]} (expected 15)")
            if did not in (120, 121, 122):
                warnings.append(f"drive_id={did} (expected 120/121/122)")
            ratio = float(vals[7])
            if not math.isfinite(ratio):
                return None
            return {
                "type": "config_dump",
                "pole_pairs": int(vals[0]),
                "cpr": int(vals[1]),
                "use_index": int(vals[2]),
                "duty_cycle_time_s": int(vals[3]),
                "ov_trip_v": int(vals[4]),
                "pitch_mm": int(vals[5]),
                "current_peak_a": int(vals[6]),
                "current_lim_tolerance": ratio,
                "dead_current_a": int(vals[8]),
                "dead_lift_counts": int(vals[9]),
                "encoder_pre_calibrated": int(vals[10]),
                "motor_pre_calibrated": int(vals[11]),
                "drive_id_idx": did_idx,
                "drive_id": did,
                "stroke_mm": int(vals[13]),
                "warnings": warnings,
            }
        except (ValueError, IndexError, OverflowError):
            return None
    if tag == "T1000" and len(parts) >= 10:
        try:
            fvals = [float(x) for x in parts[4:10]]
            if not all(math.isfinite(x) for x in fvals):
                return None
            return {
                "type": "status",
                "axis": int(parts[3]),
                "vbus_v": round(fvals[0], 2),
                "ibus_total_a": round(fvals[1], 2),
                "iq_a": round(fvals[2], 2),
                "inv_temp_c": round(fvals[3], 1),
                "pos_est": round(fvals[4], 1),
                "vel_est": round(fvals[5], 1),
            }
        except (ValueError, OverflowError):
            return None
    if tag == "T1010" and len(parts) >= 6:
        return {"type": "move_echo", "axis": parts[3], "pos": parts[4], "vel": parts[5]}
    return {"type": "raw", "line": line}


# ---------------------------------------------------------------------------
# Hardware Controller (Lock Hierarchy: _command_lock -> _a_tx_lock -> self.lock -> self._io_lock)
# Commands run one at a time under _command_lock. Only E-STOP cuts in: it bumps _stop_seq first, which cancels the
# running command's remaining frames, then waits its turn to send.
# ---------------------------------------------------------------------------

class RigController:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._a_tx_lock = threading.RLock()
        self._command_lock = threading.Lock()
        self._proxy_lock = threading.Lock()
        self._proc_lock = threading.Lock()

        self.transport = "sim"  # sim | udp | cdc
        self.armed = False
        self.detached_bench_mode = False
        self.max_slew_u16_per_sec = 10000.0
        self._tx_epoch = 0  # Incremented on stop/disarm/park/shutdown; prevents trailing A-frames
        self._stop_seq = 0  # Incremented on E-STOP only; drops Park frames an E-STOP overtook

        self.udp_target_ip = "255.255.255.255"
        self.udp_port = 20108
        self.udp_bind_ip = "0.0.0.0"
        self.cdc_port = ""
        self.cdc_fd: int | None = None
        self.udp_sock: socket.socket | None = None

        self.power_state = "PARKED"  # PARKED | PARKING | LIFTING | LIFTED | PAUSED | ESTOPPED
        self.lift_ready_at = 0.0
        # When the physical rig is known to be down: inf = raised or unknown, future = P 2 descent running.
        # Outlives transport switches, unlike power_state.
        self.rig_down_at = 0.0
        self._last_a_tx_ts = 0.0
        self._last_slew_ts = 0.0
        self._unlatch_pending = False
        self._bench_move_until = 0.0
        self._raised_over: str | None = None  # Link the rig was lifted over. USB reaches one board, UDP all three.
        self._crushed_over: set[str] = set()  # Links whose boards P 1 left at ~1980 counts/s until G goes over that link
        self._estops_running = 0
        self.pose = {"surge": 0.0, "sway": 0.0, "heave": 0.0, "roll": 0.0, "pitch": 0.0, "yaw": 0.0}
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
        self.tactile = {"rpm": 0, "throttle": 0.0, "bumps": [0.0, 0.0, 0.0, 0.0]}
        self.stream_hz = 20.0
        self.streaming = False

        self.wave = {"mode": "off", "amplitude": 0.30, "freq_hz": 0.30, "t0": 0.0, "phase": 0.0}
        self.wire_log: list[dict[str, Any]] = []
        self.last_parsed: dict[str, Any] = {}
        self.safety_warnings: list[str] = []

        # FlyPT Mover UDP proxy (View-Only preview is strictly isolated from live targets!)
        self.proxy_running = False
        self.proxy_listen_port = 20109
        self.proxy_forward = False
        self.proxy_scale = 0.5
        self.proxy_packets = 0
        self.proxy_last_frame = ""
        self.proxy_preview_axes_u16: list[int] | None = None
        self._proxy_thread: threading.Thread | None = None
        self._proxy_stop = threading.Event()

        # Fibre v0.1 Hand-Spin Monitor & Calibration Subprocesses
        self.spin_running = False
        self.spin_board = "56"
        self.spin_axis = "axis1"
        self.spin_data: dict[str, Any] = {}
        self._spin_proc: subprocess.Popen | None = None
        self._spin_thread: threading.Thread | None = None

        self._cal_proc: subprocess.Popen | None = None
        self._cal_board: str | None = None
        self._cal_axis: str | None = None
        self._cal_gen = 0
        self.cal_status: dict[str, Any] = {"running": False, "log": [], "result": None}

        # SSE subscribers & active client heartbeat dead-man watchdog
        self.subscribers: list[queue.Queue] = []
        self._last_heartbeat = time.monotonic()

        self._stop_event = threading.Event()
        self._worker = threading.Thread(target=self._loop, daemon=True)
        self._worker.start()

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

    def rig_raised(self) -> bool:
        return time.monotonic() < self.rig_down_at

    def _require_rig_down(self, action_name: str) -> None:
        if not self.rig_raised():
            return
        if math.isfinite(self.rig_down_at):
            wait = f"P2 descent still running, wait {self.rig_down_at - time.monotonic():.1f} s"
        elif self._raised_over in (None, self._link_id()):
            wait = "rig is raised, Park (P2) first"
        else:
            wait = f"rig was lifted over {self._raised_over}. Switch back to that link and Park (P2) first"
        raise PermissionError(f"Blocked '{action_name}': {wait}.")

    def require_rig_down_if_hw(self, action_name: str) -> None:
        if self.transport != "sim":
            self._require_rig_down(action_name)

    @contextmanager
    def _command(self, action_name: str) -> Iterator[int]:
        """Run one command alone. Yields the _stop_seq to pass to _refuse_if_stopped before each state change."""
        with self.lock:
            seq = self._stop_seq
            if self._estops_running:
                raise PermissionError(f"Blocked '{action_name}': E-STOP is still running. Try again.")
        with self._command_lock:
            yield seq

    @contextmanager
    def _between_frames(self, action_name: str, seq: int) -> Iterator[None]:
        """Let the A frame in flight finish and hold off the next one. Gives up at once if an E-STOP comes first."""
        while not self._a_tx_lock.acquire(timeout=0.01):
            self._refuse_if_stopped(action_name, seq)
        try:
            yield
        finally:
            self._a_tx_lock.release()

    def _refuse_if_stopped(self, action_name: str, seq: int) -> None:
        with self.lock:
            if self._stop_event.is_set():
                raise PermissionError(f"Blocked '{action_name}': the server is shutting down.")
            if self._stop_seq != seq:
                raise PermissionError(f"Blocked '{action_name}': E-STOP came first. Try again.")

    def _link_id(self) -> str:
        if self.transport == "udp":
            return f"UDP {self.udp_target_ip}:{self.udp_port} via {self.udp_bind_ip}"
        return f"USB {self.cdc_port}" if self.transport == "cdc" else "simulation"

    def _mark_raised(self) -> None:
        if not self.rig_raised():
            self._raised_over = None
        self.rig_down_at = math.inf

    def _mark_crushed(self) -> None:
        with self.lock:
            self._crushed_over.add(self._link_id())

    def _reset_pose_to_center(self) -> None:
        self.pose = {"surge": 0.0, "sway": 0.0, "heave": 0.0, "roll": 0.0, "pitch": 0.0, "yaw": 0.0}
        self.axis_override = False
        self.target_axes_u16 = [32767] * 6
        self.output_axes_u16 = [32767.0] * 6

    def _hold_current_output_position(self) -> None:
        """Freeze target_axes_u16 at current output_axes_u16 so arm/bench/proxy toggles NEVER lurch."""
        cur = [max(0, min(65535, int(round(v)))) for v in self.output_axes_u16]
        self.axis_override = True
        self.target_axes_u16 = cur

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

    def get_snapshot(self) -> dict[str, Any]:
        with self.lock:
            ik = compute_ik(self.pose)
            tgt = list(self.target_axes_u16) if self.axis_override else ik["u16"]
            out_int = [int(round(v)) for v in self.output_axes_u16]

            if self.proxy_running and not self.proxy_forward and self.proxy_preview_axes_u16 is not None and self.transport == "sim":
                shown_axes = list(self.proxy_preview_axes_u16)
            elif self.power_state in ("PARKED", "PARKING", "ESTOPPED") and self.transport != "sim":
                shown_axes = [0] * 6
            elif self.power_state in ("LIFTED", "LIFTING", "PAUSED"):
                shown_axes = out_int
            else:
                shown_axes = tgt

            now_s = time.monotonic()
            lift_rem = max(0.0, round(self.lift_ready_at - now_s, 1)) if self.power_state == "LIFTING" else 0.0
            raised = self.rig_raised()
            park_rem = max(0.0, round(self.rig_down_at - now_s, 1)) if math.isfinite(self.rig_down_at) else 0.0
            warnings = list(self.safety_warnings)
            if self.transport == "udp" and self.udp_bind_ip == "0.0.0.0" and self.udp_target_ip == "255.255.255.255":
                warnings.append("macOS 0.0.0.0 -> 255.255.255.255 routes via Wi-Fi! Select your Ethernet interface (en6) in Tab 4.")
            if self.transport != "sim" and self.power_state == "ESTOPPED" and self.rig_down_at == math.inf:
                over = "" if self._raised_over in (None, self._link_id()) else f" over {self._raised_over}"
                warnings.append(f"Rig is stopped while raised. Park (P2){over} before lifting.")
            if self.tuning["vel_limit"] < 100:
                warnings.append(f"Insecta 0.4.8-dev vdiv bug (0x0802068a): vel_limit={self.tuning['vel_limit']}% runs FASTER than 100%! Keep vel_limit=100%.")

            return {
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
                "lift_remaining_s": lift_rem,
                "park_remaining_s": park_rem,
                "rig_down": not raised,
                "pose": dict(self.pose),
                "axis_override": self.axis_override,
                "target_axes_u16": tgt,
                "axes_u16": shown_axes,
                "ik": ik,
                "tuning": dict(self.tuning),
                "tactile": {
                    "rpm": self.tactile["rpm"],
                    "throttle": self.tactile["throttle"],
                    "bumps": list(self.tactile["bumps"]),
                },
                "stream_hz": self.stream_hz,
                "streaming": self.streaming,
                "wave": {
                    "mode": self.wave["mode"],
                    "amplitude": self.wave["amplitude"],
                    "freq_hz": self.wave["freq_hz"],
                },
                "proxy": {
                    "running": self.proxy_running,
                    "listen_port": self.proxy_listen_port,
                    "forward": self.proxy_forward,
                    "scale": self.proxy_scale,
                    "packets": self.proxy_packets,
                    "last_frame": self.proxy_last_frame,
                },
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
                "warnings": warnings,
                "wire_log": list(self.wire_log[-40:]),
                "legacy_odrive_available": LEGACY_PY.exists(),
            }

    def broadcast_state(self) -> None:
        snap = self.get_snapshot()
        dead: list[queue.Queue] = []
        with self.lock:
            subs = list(self.subscribers)
        for q in subs:
            try:
                q.put_nowait(snap)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(snap)
                except Exception:
                    dead.append(q)
        if dead:
            with self.lock:
                for q in dead:
                    if q in self.subscribers:
                        self.subscribers.remove(q)

    # -- Transport Management (Atomic Swap, Strict IPv4 Validation) --

    def configure_transport(self, mode: str, udp_ip: str | None = None, udp_port: int | None = None,
                            udp_bind_ip: str | None = None, cdc_port: str | None = None) -> dict[str, Any]:
        if mode not in ("sim", "udp", "cdc"):
            raise ValueError(f"Invalid transport mode: {mode}")

        # 1. Validate ALL parameters BEFORE parking or touching existing handles!
        new_udp_ip = _validate_ipv4(udp_ip if udp_ip is not None else self.udp_target_ip, "udp_target_ip")
        new_udp_port = _finite_int(udp_port if udp_port is not None else self.udp_port, 1, 65535, "udp_port")
        with self.lock:
            if mode == "cdc" and self.cal_status["running"]:
                raise PermissionError("Cannot open USB CDC while 36A Fibre calibration is running")
            if mode == "udp" and self.proxy_running and new_udp_port == self.proxy_listen_port:
                raise ValueError(f"UDP port {new_udp_port} conflicts with active FlyPT proxy listen port — stop proxy or pick another port")
        new_udp_bind = _validate_ipv4(
            (udp_bind_ip if udp_bind_ip is not None else self.udp_bind_ip) or "0.0.0.0",
            "udp_bind_ip",
        )
        new_cdc_port = (cdc_port if cdc_port is not None else self.cdc_port).strip()
        if mode == "cdc" and not new_cdc_port:
            ports = sorted(glob.glob("/dev/cu.usbmodem*"))
            if not ports:
                raise RuntimeError("No /dev/cu.usbmodem* device found")
            new_cdc_port = ports[0]

        # 2. Pre-open UDP socket before parking (CDC re-open of same port happens after closing old)
        new_sock: socket.socket | None = None
        if mode == "udp":
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if sys.platform == "darwin" and new_udp_bind not in ("0.0.0.0", "127.0.0.1"):
                    # macOS routes 255.255.255.255 out the default route (en0/Wi-Fi)
                    # even after bind(ip, 0) unless IP_BOUND_IF (25) pins the NIC.
                    for item in discover_hardware().get("interfaces", []):
                        if item.get("ip") == new_udp_bind and item.get("iface"):
                            idx = socket.if_nametoindex(item["iface"])
                            sock.setsockopt(socket.IPPROTO_IP, 25, struct.pack("I", idx))
                            break
                sock.bind((new_udp_bind, 0))
                sock.setblocking(False)
                new_sock = sock
            except OSError:
                sock.close()
                raise

        try:
            with self._command("Transport switch") as stop_seq:
                self._swap_transport(mode, stop_seq, new_sock, new_udp_ip, new_udp_port, new_udp_bind, new_cdc_port)
        except Exception:
            if new_sock is not None:
                new_sock.close()
            raise
        finally:
            self.broadcast_state()
        return {"ok": True, "transport": self.transport, "armed": self.armed, "cdc_port": self.cdc_port}

    def _swap_transport(self, mode: str, stop_seq: int, new_sock: socket.socket | None, new_udp_ip: str,
                        new_udp_port: int, new_udp_bind: str, new_cdc_port: str) -> None:
        # 3. If currently live on hardware, disarm and park over the old transport first
        with self.lock:
            self._refuse_if_stopped("Transport switch", stop_seq)
            was_live_hw = self.transport != "sim" and self.power_state in ("LIFTING", "LIFTED", "PAUSED")
            if was_live_hw:
                self._tx_epoch += 1
                self.armed = False
                self.detached_bench_mode = False
                self.wave["mode"] = "off"
                self.streaming = False
                self.proxy_forward = False
                self.power_state = "PARKING"
                self._reset_pose_to_center()
        if was_live_hw:
            sent = self._send_park_frames(stop_seq)
            self.log_wire("SYS" if sent >= 2 else "ERR", f"Auto-park before switching transport ({sent}/3 sent)")
            if sent < 2:
                with self.lock:
                    self._refuse_if_stopped("Transport switch", stop_seq)
                    self.power_state = "ESTOPPED"
                raise RuntimeError(
                    "AUTO-PARK TX FAILED, so the switch was cancelled and the rig may still be moving. Hit E-STOP or the "
                    "physical AC cutoff. If this link is dead, switch again to leave it."
                )

        # 4. Atomically swap handles under lock hierarchy (self.lock -> self._io_lock)
        old_sock: socket.socket | None = None
        new_fd: int | None = None
        with self.lock:
            self._refuse_if_stopped("Transport switch", stop_seq)  # The E-STOP still needs the old link
            try:
                with self._io_lock:
                    self._tx_epoch += 1  # Under _io_lock, so a frame queued for the old link cannot go out on the new one
                    old_sock = self.udp_sock
                    old_fd = self.cdc_fd
                    self.udp_sock = None
                    self.cdc_fd = None
                    # Close old CDC FD before opening potentially same CDC port
                    if old_fd is not None:
                        try:
                            os.close(old_fd)
                        except OSError:
                            pass
                        old_fd = None
                    if mode == "cdc":
                        if self.cal_status["running"]:
                            raise PermissionError("Cannot open USB CDC while 36A Fibre calibration is running")
                        fd = os.open(new_cdc_port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
                        try:
                            attrs = termios.tcgetattr(fd)
                            attrs[0] = attrs[1] = attrs[3] = 0
                            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
                            termios.tcsetattr(fd, termios.TCSANOW, attrs)
                            new_fd = fd
                        except Exception:
                            os.close(fd)
                            raise
                    self.udp_sock = new_sock
                    self.cdc_fd = new_fd

                self.armed = False
                self.detached_bench_mode = False
                self.wave["mode"] = "off"
                self.streaming = False
                self.proxy_forward = False
                if mode == "sim" or not self.rig_raised():
                    self.power_state = "PARKED"
                else:
                    self.power_state = "PARKING" if math.isfinite(self.rig_down_at) else "ESTOPPED"
                self._reset_pose_to_center()
                self.transport = mode
                self.udp_target_ip = new_udp_ip
                self.udp_port = new_udp_port
                self.udp_bind_ip = new_udp_bind
                self.cdc_port = new_cdc_port

                if mode == "udp":
                    self.log_wire("SYS", f"UDP ready (DISARMED) -> {self.udp_target_ip}:{self.udp_port} (bind {self.udp_bind_ip})")
                elif mode == "cdc":
                    self.log_wire("SYS", f"USB CDC open (DISARMED, read-only until armed) -> {self.cdc_port}")
                else:
                    self.log_wire("SYS", "Simulation / Dry-Run mode active (no hardware output)")
            except Exception:
                self.transport = "sim"
                self.armed = False
                self.power_state = "PARKED"
                raise
            finally:
                if old_sock is not None:
                    try:
                        old_sock.close()
                    except OSError:
                        pass

    def set_safety(self, armed: bool | None = None, detached_bench_mode: bool | None = None,
                   max_slew: float | None = None) -> dict[str, Any]:
        # Validate ALL inputs BEFORE mutating any safety state (atomic validation!)
        clean_slew = _finite_float(max_slew, 2000.0, 25000.0, "max_slew_u16_per_sec") if max_slew is not None else None
        if armed is not None and not isinstance(armed, bool):
            raise ValueError("armed must be a boolean")
        if detached_bench_mode is not None and not isinstance(detached_bench_mode, bool):
            raise ValueError("detached_bench_mode must be a boolean")

        if armed or detached_bench_mode:
            with self._command("Arm / Bench Mode") as stop_seq:
                self._apply_safety(armed, detached_bench_mode, clean_slew, stop_seq)
        else:
            with self._command_lock:  # Disarm is never refused, not even during an E-STOP
                self._apply_safety(armed, detached_bench_mode, clean_slew)
        self.broadcast_state()
        return {
            "ok": True,
            "armed": self.armed,
            "detached_bench_mode": self.detached_bench_mode,
            "max_slew_u16_per_sec": self.max_slew_u16_per_sec,
        }

    def _apply_safety(self, armed: bool | None, detached_bench_mode: bool | None, clean_slew: float | None,
                      stop_seq: int | None = None) -> None:
        need_stop = False
        with self.lock:
            if stop_seq is not None:
                self._refuse_if_stopped("Arm / Bench Mode", stop_seq)
            if armed is True:
                if self.transport == "sim":
                    raise ValueError("Switch transport to UDP or USB CDC before arming hardware")
                if self.cal_status["running"]:
                    raise PermissionError("Cannot ARM motion transport while 36A Fibre calibration is running")

            if armed is not None:
                self.armed = armed
                if not self.armed:
                    self._tx_epoch += 1
                    self.wave["mode"] = "off"
                    self.streaming = False
                    self.proxy_forward = False
                    self.detached_bench_mode = False
                    self._bench_move_until = 0.0
                    # A frames stop on disarm, which halts UDP motion via the 150 ms latch. P 3 ignores that latch.
                    if self.transport != "sim" and self.power_state in ("LIFTING", "LIFTED", "PAUSED"):
                        # An E-STOP waiting for its turn sends its own P 1, and extra ones would toggle hold_zero
                        need_stop = not self._estops_running and (self.transport == "cdc" or self.power_state == "LIFTING")
                        if self.power_state == "LIFTED":
                            self.power_state = "PAUSED"
                            self._hold_current_output_position()
                        elif self.power_state == "LIFTING":
                            self.power_state = "ESTOPPED"
                        if need_stop:
                            self._mark_crushed()
                    else:
                        self.axis_override = False
                else:
                    self._last_heartbeat = time.monotonic()
                    if self.power_state in ("LIFTED", "PAUSED"):
                        self._hold_current_output_position()
                self.log_wire("SYS", f"Hardware output {'ARMED' if self.armed else 'DISARMED'}")

            if detached_bench_mode is not None:
                self.detached_bench_mode = detached_bench_mode
                if not detached_bench_mode:
                    if self.power_state in ("LIFTED", "PAUSED"):
                        self._hold_current_output_position()
                    else:
                        self.axis_override = False
                        self.target_axes_u16 = compute_ik(self.pose)["u16"]
                self.log_wire("SYS", f"Detached Bench Mode: {'ON' if self.detached_bench_mode else 'OFF'}")

            if clean_slew is not None:
                self.max_slew_u16_per_sec = clean_slew
            frame_seq = self._stop_seq
            stop_cmd = "P 1" if self.transport == "cdc" else "P1"

        if need_stop:
            stops = 0
            for i in range(2):
                ok, _ = self.send_raw(stop_cmd, flush_cdc=(i == 0), require_stop_seq=frame_seq)
                stops += ok
                time.sleep(0.01)
            with self.lock:
                superseded = self._stop_seq != frame_seq
            if stops == 0 and not superseded:
                self.broadcast_state()
                raise RuntimeError("DISARM STOP TX FAILED — HIT PHYSICAL AC CUTOFF IMMEDIATELY!")

    def _write_all_cdc(self, fd: int, payload: bytes, flush_first: bool = False) -> None:
        if flush_first:
            try:
                termios.tcflush(fd, termios.TCOFLUSH)
            except (OSError, termios.error):
                pass
        view = memoryview(payload)
        sent = 0
        deadline = time.monotonic() + 0.25
        while sent < len(payload):
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("CDC write timed out")
            _, w, _ = select.select([], [fd], [], min(0.05, rem))
            if not w:
                continue
            try:
                n = os.write(fd, view[sent:])
            except BlockingIOError:
                continue
            if n <= 0:
                raise OSError("CDC short write")
            sent += n

    def _is_superseded(self, epoch: int | None, stop_seq: int | None = None) -> bool:
        return (
            (epoch is not None and self._tx_epoch != epoch)
            or (stop_seq is not None and self._stop_seq != stop_seq)
        )

    def send_raw(self, line: str, expect_reply: bool = False, quiet: bool = False,
                 flush_cdc: bool = False, require_epoch: int | None = None,
                 require_stop_seq: int | None = None) -> tuple[bool, list[str]]:
        """
        Send one CR-terminated ASCII command.
        If `require_epoch` is set (for live motion A-frames), verifies `self._tx_epoch == require_epoch`
        inside `_io_lock` so zero trailing motion frames can transmit after E-STOP/Park/Disarm.
        `require_stop_seq` does the same for Park frames, which only an E-STOP may cancel.
        """
        clean = _validate_ascii_line(line)
        payload = (clean + "\r").encode("ascii")
        replies: list[str] = []

        with self.lock:
            tr = self.transport
            udp_dest = (self.udp_target_ip, self.udp_port)
            if self._is_superseded(require_epoch, require_stop_seq):
                return False, replies
        if not quiet:
            self.log_wire("TX", f"[{tr}] {clean}")

        if tr == "sim":
            if clean == "c8":
                sim_reply = "D1 T999 0 35700666019926"
                self.log_wire("RX", sim_reply, parse_insecta_reply(sim_reply))
                replies.append(sim_reply)
            elif clean.startswith("C 8 "):
                sim_reply = "D1 T1001 0 4 4096 1 1 25 15 70 1.25 30 150 1 1 2 600"
                self.log_wire("RX", sim_reply, parse_insecta_reply(sim_reply))
                replies.append(sim_reply)
            return True, replies

        if tr == "udp":
            err_msg: str | None = None
            with self._io_lock:
                if self._is_superseded(require_epoch, require_stop_seq):
                    return False, replies
                sock = self.udp_sock
                if sock is None:
                    err_msg = "UDP socket is not open"
                else:
                    try:
                        sock.sendto(payload, udp_dest)
                    except OSError as exc:
                        err_msg = f"UDP send failed: {exc}"
            if err_msg is not None:
                self.log_wire("ERR", err_msg)
                return False, replies
            if expect_reply:
                deadline = time.monotonic() + 0.30
                while time.monotonic() < deadline:
                    with self._io_lock:
                        sock = self.udp_sock
                        if sock is None:
                            break
                        r, _, _ = select.select([sock], [], [], 0.04)
                        if not r:
                            continue
                        try:
                            data, addr = sock.recvfrom(2048)
                        except OSError:
                            break
                    for ln in data.decode("ascii", "ignore").splitlines():
                        ln = ln.strip()
                        if ln:
                            self.log_wire("RX", f"({addr[0]}) {ln}", parse_insecta_reply(ln))
                            replies.append(ln)
            return True, replies

        if tr == "cdc":
            err_msg = None
            with self._io_lock:
                if self._is_superseded(require_epoch, require_stop_seq):
                    return False, replies
                fd = self.cdc_fd
                if fd is None:
                    err_msg = "USB CDC port is not open"
                else:
                    try:
                        self._write_all_cdc(fd, payload, flush_first=flush_cdc)
                    except OSError as exc:
                        err_msg = f"CDC write failed: {exc}"
            if err_msg is not None:
                self.log_wire("ERR", err_msg)
                return False, replies
            if expect_reply:
                time.sleep(0.15)
                buf = b""
                deadline = time.monotonic() + 0.30
                while time.monotonic() < deadline:
                    with self._io_lock:
                        fd = self.cdc_fd
                        if fd is None:
                            break
                        r, _, _ = select.select([fd], [], [], 0.04)
                        if not r:
                            if buf:
                                break
                            continue
                        try:
                            chunk = os.read(fd, 4096)
                        except OSError:
                            break
                    if not chunk:
                        break
                    buf += chunk
                for ln in buf.decode("ascii", "ignore").splitlines():
                    ln = ln.strip()
                    if ln:
                        self.log_wire("RX", ln, parse_insecta_reply(ln))
                        replies.append(ln)
            return True, replies

        return False, replies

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
        payload = ("\r".join(cleaned) + "\r").encode("ascii")
        with self.lock:
            tr = self.transport
            udp_dest = (self.udp_target_ip, self.udp_port)
            if self._is_superseded(require_epoch):
                return False
        if not quiet:
            self.log_wire("TX", f"[{tr}] {' ; '.join(cleaned)}")
        if tr == "sim":
            return True
        if tr != "udp":
            return False
        err_msg: str | None = None
        with self._io_lock:
            if self._is_superseded(require_epoch):
                return False
            sock = self.udp_sock
            if sock is None:
                err_msg = "UDP socket is not open"
            else:
                try:
                    sock.sendto(payload, udp_dest)
                except OSError as exc:
                    err_msg = f"UDP send failed: {exc}"
        if err_msg is not None:
            self.log_wire("ERR", err_msg)
            return False
        return True

    # -- Subprocess Kill Helpers (Serial-Pinned Synchronous Fibre Abort, Zero Launch Race) --

    def _kill_fibre_procs(self) -> tuple[bool, bool]:
        """Returns (killed_cal, idle_abort_ok). Synchronously commands ODrive IDLE when aborting calibration."""
        killed_cal = False
        cal_board: str | None = None
        cal_axis: str | None = None
        with self._proc_lock:
            self._cal_gen += 1
            for attr in ("_spin_proc", "_cal_proc"):
                p = getattr(self, attr)
                if p is not None and p.poll() is None:
                    if attr == "_cal_proc":
                        killed_cal = True
                        cal_board = self._cal_board
                        cal_axis = self._cal_axis
                    try:
                        p.terminate()
                        p.wait(timeout=0.5)
                    except Exception:
                        try:
                            p.kill()
                            p.wait(timeout=0.5)
                        except Exception:
                            pass
                setattr(self, attr, None)
            self._cal_board = None
            self._cal_axis = None

        with self.lock:
            self.spin_running = False
            if killed_cal:
                self.cal_status["running"] = False
                self.cal_status["log"].append("ABORTED BY E-STOP — commanding target ODrive axis to IDLE!")
                self.cal_status["result"] = {"ok": False, "aborted": True}

        if not killed_cal:
            return False, True

        idle_ok = False
        if cal_board in EXPECTED_BOARD_SERIALS and cal_axis in ("axis0", "axis1") and LEGACY_PY.exists():
            exp_sn = EXPECTED_BOARD_SERIALS[cal_board]
            env = dict(os.environ)
            env["DYLD_LIBRARY_PATH"] = "/opt/homebrew/lib"
            idle_script = (
                "import sys, odrive\n"
                f"o = odrive.find_any(serial_number='{exp_sn:012X}', timeout=5)\n"
                f"assert o.serial_number == {exp_sn}\n"
                f"getattr(o, {cal_axis!r}).requested_state = 1\n"
            )
            try:
                res = subprocess.run([str(LEGACY_PY), "-c", idle_script], env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=7)
                idle_ok = (res.returncode == 0)
            except Exception:
                idle_ok = False
        return True, idle_ok

    # -- High-level Insecta Power Commands --

    def _tuning_line(self) -> str:
        with self.lock:
            t = self.tuning
            # vel_limit stays pinned to 100: 0x0802068a divides by it, so lower values run faster
            return f"G 0 100 {t['accel']} {t['gain']} {t['response']} {t['rpm_gain']} {t['travel']}"

    def _send_tuning(self, **send_opts: Any) -> bool:
        """Send G, which undoes the vel_limit crush P 1 leaves behind. Callers hold _command_lock, so P 1 cannot race it."""
        ok, _ = self.send_raw(self._tuning_line(), **send_opts)
        if ok:
            with self.lock:
                self._crushed_over.discard(self._link_id())
        return ok

    def send_console(self, cmd: str, epoch: int | None) -> list[str]:
        ok, replies = self.send_raw(cmd, expect_reply=True, require_epoch=epoch)
        self.broadcast_state()
        if not ok:
            raise RuntimeError(f"Command TX failed: {cmd}")
        return replies

    def _start_descent_timer(self) -> None:
        if self._raised_over in (None, self._link_id()):
            self.rig_down_at = time.monotonic() + (PARK_CRAWL_S if self._crushed_over else PARK_DESCENT_S)

    def _send_park_frames(self, stop_seq: int) -> int:
        """
        Send P 2 three times and start the descent timer. Returns how many frames went out.
        Firmware swallows a lone P 2 after 150 ms without A frames, so fewer than two is not a park.
        """
        with self.lock:
            tr = self.transport
            crushed = tr != "sim" and bool(self._crushed_over)
            if tr != "sim":
                self._mark_raised()
        # Flush once, on whichever frame goes first: flushing at P 2 would discard the G queued ahead of it.
        flush = tr == "cdc"
        if crushed:
            flush = not self._send_tuning(flush_cdc=flush, require_stop_seq=stop_seq) and flush
        sent = 0
        for i in range(3):
            ok, _ = self.send_raw("P 2" if tr == "cdc" else "P2", quiet=(i > 0), flush_cdc=(i == 0 and flush), require_stop_seq=stop_seq)
            sent += ok
            if self._stop_seq != stop_seq:
                break
            if tr != "sim":
                time.sleep(0.03)  # Also after the last frame: a flush or close right behind it would discard it
        with self.lock:
            if tr != "sim" and sent >= 2 and not self._is_superseded(None, stop_seq):
                self._start_descent_timer()
        return sent

    def _estop_transmit(self) -> tuple[str, int, int]:
        """Drop to ESTOPPED and send the stop frames. Returns (transport, frames sent, frames tried)."""
        with self._command_lock:
            with self.lock:
                self.detached_bench_mode = False
                self.wave["mode"] = "off"
                self.streaming = False
                self.proxy_forward = False
                self.power_state = "ESTOPPED"
                self.lift_ready_at = 0.0
                self._bench_move_until = 0.0
                self._reset_pose_to_center()
                tr = self.transport
                if tr != "sim" and self.rig_raised():
                    self.rig_down_at = math.inf
                elif tr != "sim":
                    self._raised_over = None

            # CDC: P 1 twice, 10 ms apart. More would toggle hold_zero.
            cmd = "P 1" if tr == "cdc" else "P2"
            n_frames = 2 if tr == "cdc" else 5
            spacing = 0.01 if tr == "cdc" else 0.03
            sent = 0
            if tr == "cdc":
                self._mark_crushed()
            for i in range(n_frames):
                ok, _ = self.send_raw(cmd, quiet=(i > 0), flush_cdc=(i == 0 and tr == "cdc"))
                sent += ok
                if tr != "sim" and i + 1 < n_frames:
                    time.sleep(spacing)
            if tr == "udp" and sent >= 2:
                if self._crushed_over:
                    self._send_tuning()
                with self.lock:
                    self._start_descent_timer()
            return tr, sent, n_frames

    def power_command(self, action: str) -> dict[str, Any]:
        if action != "estop":
            with self._command(f"Power '{action}'") as stop_seq:
                return self._run_power_action(action, stop_seq)
        with self.lock:
            self._estops_running += 1  # Refuses new commands until the cleanup is done too
            self._stop_seq += 1
            self._tx_epoch += 1
            self.armed = False
        try:
            return self._run_estop()
        finally:
            with self.lock:
                self._estops_running -= 1

    def _run_estop(self) -> dict[str, Any]:
        # Stop frames go out before the slow libusb/Fibre cleanup.
        tr, tx_successes, n_frames = self._estop_transmit()
        killed_cal, cal_idle_ok = self._kill_fibre_procs()
        if killed_cal and not cal_idle_ok:
            self.log_wire("ERR", "E-STOP FIBRE IDLE ABORT FAILED — HIT PHYSICAL AC CUTOFF IMMEDIATELY!")
            self.broadcast_state()
            raise RuntimeError("CALIBRATION IDLE ABORT FAILED — HIT PHYSICAL AC CUTOFF IMMEDIATELY!")
        if tr != "sim" and tx_successes < (2 if tr == "udp" else 1):  # The latch swallows a lone UDP P2
            self.log_wire("ERR", f"E-STOP TX FAILED ({tx_successes}/{n_frames} sent) — HIT PHYSICAL AC CUTOFF IMMEDIATELY!")
            self.broadcast_state()
            raise RuntimeError("SOFTWARE E-STOP TX FAILED — HIT PHYSICAL AC CUTOFF IMMEDIATELY!")
        self.log_wire("SYS", f"E-STOP EXECUTED ({tx_successes}/{n_frames} stop frames sent, hardware DISARMED)")
        self.broadcast_state()
        return {"ok": True, "power_state": "ESTOPPED", "armed": False, "tx_sent": tx_successes}

    def _run_power_action(self, action: str, stop_seq: int) -> dict[str, Any]:
        if action == "park":
            # A failed park has to restore exactly what was sent
            with self._between_frames("P2 Park", stop_seq), self.lock:
                self._refuse_if_stopped("P2 Park", stop_seq)
                self._tx_epoch += 1
                prev_state = self.power_state
                prev_lift_ready, prev_down_at = self.lift_ready_at, self.rig_down_at
                prev_output = list(self.output_axes_u16)
                self.wave["mode"] = "off"
                self.streaming = False
                self.proxy_forward = False
                self.lift_ready_at = 0.0
                self._bench_move_until = 0.0
                self._reset_pose_to_center()
                tr = self.transport
                self.power_state = "PARKED" if tr == "sim" else "PARKING"
                if tr != "sim":
                    self._mark_raised()
            sent = self._send_park_frames(stop_seq)
            with self.lock:
                if tr != "sim" and self._stop_seq != stop_seq:
                    raise RuntimeError("Park superseded by E-STOP")
                if tr != "sim" and sent >= 2 and self.rig_down_at == math.inf:
                    self.power_state = "ESTOPPED"  # This link cannot reach every board that was lifted
                failed = tr != "sim" and sent < 2
                if failed:
                    self.armed = False
                    self.detached_bench_mode = False
                    if sent == 1:
                        self.power_state = "ESTOPPED"
                    else:
                        self.lift_ready_at, self.rig_down_at = prev_lift_ready, prev_down_at
                        self.output_axes_u16 = prev_output
                        self._hold_current_output_position()
                        self.power_state = "PAUSED" if prev_state == "LIFTED" else prev_state
            if failed:
                self.log_wire("ERR", f"PARK TX FAILED ({sent}/3 sent) — DISARMED; HIT PHYSICAL AC CUTOFF!")
                self.broadcast_state()
                raise RuntimeError("PARK TX FAILED — DISARMED! Verify transport or hit physical AC cutoff.")
            self.broadcast_state()
            return {"ok": True, "power_state": self.power_state, "armed": self.armed}

        if action == "pause":
            with self.lock:
                self._refuse_if_stopped("P1 Freeze", stop_seq)
                if self.power_state in ("LIFTING", "PARKING"):
                    raise ValueError(f"Cannot Freeze while {self.power_state}; click P2 Park or E-STOP instead.")
                self._tx_epoch += 1
                self.wave["mode"] = "off"
                self.streaming = False
                self.proxy_forward = False
                tr = self.transport
                if self.power_state == "LIFTED":
                    self.power_state = "PAUSED"
                    self._hold_current_output_position()
                epoch = self._tx_epoch
            if tr == "cdc":
                self._mark_crushed()
                self.send_raw("P 1", flush_cdc=True, require_epoch=epoch)
            else:
                self.log_wire("SYS", "PAUSED (motion stream frozen — 150ms charge_pump holds zero velocity)")
            self.broadcast_state()
            return {"ok": True, "power_state": self.power_state, "armed": self.armed}

        if action == "lift":
            with self.lock:
                self._refuse_if_stopped("P3 Lift", stop_seq)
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
                self._tx_epoch += 1
                epoch = self._tx_epoch
                self.wave["mode"] = "off"
                self.streaming = False
                self.proxy_forward = False
                self._reset_pose_to_center()
                tr = self.transport
                if tr == "sim":
                    self.power_state = "LIFTED"
                    self.lift_ready_at = 0.0
                else:
                    # Firmware P 3 takes 8.03 s (40% travel) to 8.94 s (100% travel) -> 10.0 s lockout!
                    self.power_state = "LIFTING"
                    self.lift_ready_at = time.monotonic() + 10.0
                    self.rig_down_at = math.inf
                    self._raised_over = self._link_id()
            # On BOTH USB CDC and transparent USR-TCP232-T2 UDP, ALWAYS send G 0 100 ... before P3
            # (pins vel_limit=100 to avoid 0x0802068a vdiv inversion bug & restores after P 1).
            if tr in ("cdc", "udp"):
                if not self._send_tuning(require_epoch=epoch):
                    with self.lock:
                        if self._tx_epoch == epoch:
                            self.power_state = "PARKED"
                            self.lift_ready_at = 0.0
                            self.rig_down_at = 0.0
                    self.broadcast_state()
                    raise RuntimeError(f"P3 Lift aborted: {tr.upper()} tuning TX failed or superseded")
            cmd = "P 3" if tr == "cdc" else "P3"
            ok, _ = self.send_raw(cmd, require_epoch=epoch)
            if not ok:
                with self.lock:
                    if self._tx_epoch == epoch:
                        self.power_state = "PARKED"
                        self.lift_ready_at = 0.0
                        self.rig_down_at = 0.0
                self.broadcast_state()
                raise RuntimeError("P3 Lift TX failed or superseded by stop")
            self.broadcast_state()
            return {"ok": True, "power_state": self.power_state, "armed": self.armed}

        if action == "resume":
            with self.lock:
                self._refuse_if_stopped("P0 Resume", stop_seq)
                self.require_motion_armed("P0 Resume")
                if self.power_state != "PAUSED":
                    raise ValueError("Can only resume from PAUSED state; use P3 Lift from PARKED or ESTOPPED")
                epoch = self._tx_epoch
                self._hold_current_output_position()
                if self.transport == "sim":
                    self.power_state = "LIFTED"
                tr = self.transport
            if tr != "sim":
                g_ok = self._send_tuning(require_epoch=epoch)
                with self.lock:
                    superseded = self._is_superseded(epoch)
                    if g_ok and not superseded:
                        self._unlatch_pending = True
                        self.power_state = "LIFTED"
                if g_ok and not superseded:
                    with self._between_frames("P0 Resume", stop_seq):
                        self._step_slew_and_send(0.0)
                with self.lock:
                    resumed = self.power_state == "LIFTED" and not self._unlatch_pending and not self._is_superseded(epoch)
                    if not resumed and not self._is_superseded(epoch):
                        self.power_state = "PAUSED"
                if not resumed:
                    self.broadcast_state()
                    raise RuntimeError("P0 Resume TX failed or superseded by stop")
                self.log_wire("SYS", "RESUMED motion output (G 0 -> A 1..6 -> P0)")
            self.broadcast_state()
            return {"ok": True, "power_state": self.power_state, "armed": self.armed}

        raise ValueError(f"Unknown power action: {action}")

    def _build_native_a_lines(self, axes: list[int]) -> list[str]:
        """Native ODrive 0.4.8-dev UART4 A-commands (forwarded raw by transparent USR-TCP232-T2)."""
        return [f"A {idx} {val}" for idx, val in enumerate(axes, start=1)]

    def _send_a_frame(self, tr: str, axes: list[int], tuning: str | None, epoch: int) -> int:
        """Send one six-axis frame. Returns how many axes went out: all or none on UDP, possibly fewer on USB."""
        lines = self._build_native_a_lines(axes)
        if tr != "cdc":
            batch = [tuning, *lines] if tuning else lines
            return 6 if self.send_udp_batch(batch, quiet=True, require_epoch=epoch) else 0
        for sent, ln in enumerate(lines):
            if not self.send_raw(ln, quiet=True, require_epoch=epoch)[0]:
                return sent
        return 6

    def _step_slew_and_send(self, dt: float, proxy_axes: list[int] | None = None, proxy_tuning: str | None = None) -> bool:
        """
        Only writer of A frames. Slews toward the target, sends, and then records only the axes that went out,
        so output_axes_u16 never runs ahead of the rig, not even for a pause that lands mid-send. Clears the firmware latch with A -> 20 ms -> P 0 after a gap.
        While FlyPT forwarding owns motion, worker calls only repeat the last output to keep the latch open.
        """
        with self._a_tx_lock:
            with self.lock:
                hw = self.transport != "sim"
                if self.power_state != "LIFTED" or (hw and not self.armed):
                    return False
                now_tx = time.monotonic()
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
                    max_dt = 1.5 / max(15.0, min(60.0, float(self.stream_hz)))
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
                    self._last_slew_ts = time.monotonic()  # After the send: a stall must not buy the next frame a bigger step
                if n_sent < 6:
                    return False
                self._last_a_tx_ts = now_tx
            if unlatch:
                time.sleep(0.02)
                ok, _ = self.send_raw("P 0" if tr == "cdc" else "P0", quiet=True, require_epoch=epoch)
                if ok:
                    with self.lock:
                        self._unlatch_pending = False
            return True

    def push_tuning(self) -> None:
        with self.lock:
            if self.transport != "sim" and not self.armed:
                return
        with self._command("Tuning"):
            with self.lock:
                epoch, tr = self._tx_epoch, self.transport
                if tr == "sim" or not self.armed:
                    return
            self._send_tuning(require_epoch=epoch)

    def push_tactile(self) -> None:
        with self.lock:
            if self.transport != "sim" and not self.armed:
                return
            epoch = self._tx_epoch
            tr = self.transport
            tac = {"rpm": self.tactile["rpm"], "throttle": self.tactile["throttle"], "bumps": list(self.tactile["bumps"])}
        b = tac["bumps"]
        lines = [
            f"T 48 {tac['rpm']} 0 0 0",
            f"E2 {tac['throttle']:.3f}",
            f"T 100 {b[0]:.3f} {b[1]:.3f} {b[2]:.3f} {b[3]:.3f}",
        ]
        if tr == "cdc":
            for ln in lines:
                self.send_raw(ln, require_epoch=epoch)
        elif tr == "udp":
            self.send_udp_batch(lines, quiet=False, require_epoch=epoch)

    # -- Background Loop --

    def _loop(self) -> None:
        last_tick = time.monotonic()
        last_sse = 0.0
        last_stream = last_tick
        while not self._stop_event.is_set():
            try:
                now = time.monotonic()
                dt_loop = max(0.0, min(0.1, now - last_tick))
                last_tick = now
                should_stream = False
                trip_watchdog = False
                lift_settled = False

                with self.lock:
                    if self.power_state == "LIFTING" and now >= self.lift_ready_at:
                        self.power_state = "LIFTED"
                        lift_settled = True
                        self._unlatch_pending = True
                        self.log_wire("SYS", "P3 Lift settling complete (10s) -> LIFTED (A 1..6 -> P0, then live motion)")
                    elif self.power_state == "PARKING" and now >= self.rig_down_at:
                        self.power_state = "PARKED"
                        self.log_wire("SYS", "P2 Park descent complete -> PARKED")

                    # Dead-Man Watchdog covers armed hardware (including PAUSED & active bench moves) AND 36A calibration!
                    active_hw = (
                        (self.transport != "sim" and self.armed and (
                            self.power_state in ("LIFTING", "LIFTED", "PAUSED")
                            or self.proxy_forward
                            or self.wave["mode"] != "off"
                            or self.streaming
                            or now < self._bench_move_until
                        ))
                        or self.cal_status["running"]
                    )
                    if active_hw and ((not self.subscribers) or (now - self._last_heartbeat) > 2.5):
                        trip_watchdog = True

                    proxy_owns_tx = self.proxy_running and self.proxy_forward
                    mode = self.wave["mode"]
                    if not trip_watchdog and not proxy_owns_tx and mode != "off" and self.power_state == "LIFTED":
                        dt_wave = now - self.wave["t0"]
                        env = min(1.0, max(0.0, dt_wave / 1.5))
                        amp = max(0.0, min(1.0, float(self.wave["amplitude"]))) * env
                        freq = max(0.05, min(1.0, float(self.wave["freq_hz"])))
                        self.wave["phase"] = (self.wave["phase"] + 2.0 * math.pi * freq * dt_loop) % (2.0 * math.pi)
                        s = math.sin(self.wave["phase"])
                        c = math.cos(self.wave["phase"])
                        self.axis_override = False
                        if mode == "heave_sine":
                            self.pose = {"surge": 0.0, "sway": 0.0, "heave": s * 70.0 * amp, "roll": 0.0, "pitch": 0.0, "yaw": 0.0}
                        elif mode == "roll_rock":
                            self.pose = {"surge": 0.0, "sway": 0.0, "heave": 0.0, "roll": s * 8.0 * amp, "pitch": 0.0, "yaw": 0.0}
                        elif mode == "pitch_nod":
                            self.pose = {"surge": 0.0, "sway": 0.0, "heave": 0.0, "roll": 0.0, "pitch": s * 8.0 * amp, "yaw": 0.0}
                        elif mode == "circle_orbit":
                            self.pose = {"surge": c * 50.0 * amp, "sway": s * 50.0 * amp, "heave": 0.0, "roll": s * 5.0 * amp, "pitch": c * 5.0 * amp, "yaw": 0.0}
                        elif mode == "axis_sweep":
                            if self.transport == "sim" or self.detached_bench_mode:
                                self.axis_override = True
                                active = int(dt_wave * 0.5) % 6
                                self.target_axes_u16 = [32767] * 6
                                self.target_axes_u16[active] = int(32767 + s * 10000 * amp)
                            else:
                                self.wave["mode"] = "off"
                        should_stream = True
                    elif not trip_watchdog and self.power_state == "LIFTED" and self.transport != "sim" and self.armed:
                        # Keep >= 15-20 Hz A keepalives running on armed LIFTED hardware so 150ms charge_pump never latches!
                        should_stream = True
                    elif not trip_watchdog and not proxy_owns_tx and self.streaming and self.power_state == "LIFTED":
                        should_stream = True
                    elif not trip_watchdog and not proxy_owns_tx and self.power_state == "LIFTED" and self.transport == "sim":
                        tgt = list(self.target_axes_u16) if self.axis_override else compute_ik(self.pose)["u16"]
                        if any(abs(tgt[i] - self.output_axes_u16[i]) > 2.0 for i in range(6)):
                            should_stream = True
                    interval = PROXY_HOLD_POLL_S if proxy_owns_tx else 1.0 / max(15.0, min(60.0, float(self.stream_hz)))

                if trip_watchdog:
                    self.log_wire("ERR", "DEAD-MAN WATCHDOG (>2.5s no browser heartbeat) -> E-STOP + DISARM!")
                    try:
                        self.power_command("estop")
                    except Exception as exc:
                        self.log_wire("ERR", f"Watchdog E-STOP error: {exc}")
                elif lift_settled:
                    self._step_slew_and_send(0.0)
                    last_stream = now
                elif should_stream:
                    if (now - last_stream) >= interval:
                        self._step_slew_and_send(now - last_stream)
                        last_stream = now
                else:
                    # Keep last_stream fresh while idle/proxying so first move after handoff never leaps!
                    last_stream = now

                if (now - last_sse) >= 0.08:
                    self.broadcast_state()
                    last_sse = now

            except Exception as exc:
                self.log_wire("ERR", f"Worker loop exception: {exc} -> triggering safe disarm!")
                try:
                    self.power_command("estop")
                except Exception:
                    pass

            time.sleep(0.01)

    # -- FlyPT Mover UDP Relay Proxy (Isolated View-Only + Single-Writer Forwarding) --

    def start_proxy(self, listen_port: int, forward: bool, scale: float) -> dict[str, Any]:
        port = _finite_int(listen_port, 1024, 65535, "listen_port")
        sc_clean = _finite_float(scale, 0.1, 1.0, "scale")
        with self.lock:
            if port == self.udp_port:
                raise ValueError(f"FlyPT proxy listen port ({port}) must differ from rig UDP target port ({self.udp_port}) to prevent broadcast feedback loops")
            if forward:
                self.require_motion_armed("FlyPT Live Proxy Forward")
                if self.transport == "cdc":
                    raise ValueError("FlyPT UDP proxy live forwarding is only supported on UDP or SIM transport (not single-board CDC)")

        with self._proxy_lock:
            self._stop_proxy_unlocked()
            ready_evt = threading.Event()
            bind_err: list[str] = []

            # Re-validate under self.lock AFTER stopping old proxy (prevents E-STOP/CDC TOCTOU race!)
            with self.lock:
                if port == self.udp_port:
                    raise ValueError(f"FlyPT proxy listen port ({port}) must differ from rig UDP target port ({self.udp_port})")
                if forward:
                    self.require_motion_armed("FlyPT Live Proxy Forward")
                    if self.transport == "cdc":
                        raise ValueError("FlyPT UDP proxy live forwarding is only supported on UDP or SIM transport (not single-board CDC)")
                self.proxy_listen_port = port
                self.proxy_forward = bool(forward)
                self.proxy_scale = sc_clean
                self.proxy_packets = 0
                self.proxy_preview_axes_u16 = None
                if forward:
                    self.wave["mode"] = "off"
                    self.streaming = False
                self._proxy_stop.clear()

            def _run() -> None:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind(("0.0.0.0", port))
                except OSError as exc:
                    bind_err.append(str(exc))
                    self.log_wire("ERR", f"FlyPT proxy bind :{port} failed: {exc}")
                    with self.lock:
                        self.proxy_running = False
                        self.proxy_forward = False
                    ready_evt.set()
                    return
                sock.setblocking(False)
                with self.lock:
                    self.proxy_running = True
                ready_evt.set()
                self.log_wire("SYS", f"FlyPT UDP proxy listening on 0.0.0.0:{port} ({'LIVE' if forward else 'VIEW-ONLY'})")
                last_pkt = time.monotonic()
                last_fwd_g: tuple[int, ...] | None = None
                try:
                    while not self._proxy_stop.is_set():
                        r, _, _ = select.select([sock], [], [], 0.1)
                        if not r:
                            continue
                        data, _addr = sock.recvfrom(2048)
                        text = data.decode("ascii", "ignore").strip()
                        if not text:
                            continue
                        now_p = time.monotonic()
                        dt_p = max(0.0, min(0.2, now_p - last_pkt))
                        last_pkt = now_p
                        fwd_axes: list[int] | None = None
                        parsed_g: tuple[int, int, int, int, int, int] | None = None
                        park_req = False
                        with self.lock:
                            self.proxy_packets += 1
                            self.proxy_last_frame = text[:160]
                            fwd = self.proxy_forward and self.transport != "cdc" and (self.transport == "sim" or self.armed)
                            lifted = self.power_state == "LIFTED"
                            sc = self.proxy_scale
                            raw_lines = [ln.strip() for ln in re.split(r"[\r\n]+", text) if ln.strip()]
                            parts = raw_lines[0].split() if len(raw_lines) == 1 else []
                            # Parse either FlyPT 14-arg A-frame OR native multi-line A 1..6 batch
                            parsed_axes: list[float] | None = None
                            if len(parts) >= 7 and parts[0] == "A":
                                try:
                                    raw_axes = [_finite_float(parts[i], 0.0, 65535.0, f"A{i}") for i in range(1, 7)]
                                    t = self.tuning
                                    _ = _finite_int(parts[7], 0, 16383, "rpm") if len(parts) > 7 else 0
                                    _ = _finite_int(parts[8], 0, 100, "acc") if len(parts) > 8 else 0
                                    g_keys = ("vel_limit", "accel", "gain", "response", "rpm_gain")
                                    capped_g = []
                                    for idx, gk in enumerate(g_keys):
                                        lo = 0 if gk == "rpm_gain" else 10
                                        in_g = _finite_int(parts[9 + idx], lo, 100, gk) if len(parts) > (9 + idx) else t[gk]
                                        capped_g.append(max(lo, min(in_g, int(t[gk]))))
                                    pinned_travel = max(20, min(100, int(t["travel"])))
                                    parsed_axes = raw_axes
                                    # Pin vel_limit=100 on USR-TCP232-T2 G 0 due to 0x0802068a vdiv inversion bug!
                                    parsed_g = (100, capped_g[1], capped_g[2], capped_g[3], capped_g[4], pinned_travel)
                                except (ValueError, OverflowError):
                                    parsed_axes = None
                            elif len(raw_lines) >= 1 and all(ln.startswith("A ") and len(ln.split()) == 3 for ln in raw_lines):
                                try:
                                    ax_map: dict[int, float] = {}
                                    for ln in raw_lines:
                                        p2 = ln.split()
                                        ax_i = _finite_int(p2[1], 1, 6, "axis")
                                        ax_map[ax_i] = _finite_float(p2[2], 0.0, 65535.0, f"A{ax_i}")
                                    if len(ax_map) == 6:
                                        parsed_axes = [ax_map[i] for i in range(1, 7)]
                                        t = self.tuning
                                        parsed_g = (100, int(t["accel"]), int(t["gain"]), int(t["response"]), int(t["rpm_gain"]), max(20, min(100, int(t["travel"]))))
                                except (ValueError, OverflowError):
                                    parsed_axes = None

                            if parsed_axes is not None:
                                scaled = [
                                    max(0, min(65535, int(round(32767.0 + (v - 32767.0) * sc))))
                                    for v in parsed_axes
                                ]
                                # View-Only updates isolated preview ONLY — NEVER touches live targets!
                                self.proxy_preview_axes_u16 = scaled
                                if fwd and lifted:
                                    fwd_axes = scaled
                            elif any(ln in ("P2", "P 2") for ln in raw_lines) and fwd:
                                park_req = True
                            elif any(re.match(r"^P\s*0*3\b", ln, re.I) for ln in raw_lines):
                                self.log_wire("SYS", "Blocked remote P3 Lift from FlyPT proxy (click P3 Lift in GUI instead)")
                        if park_req:
                            try:
                                self.power_command("park")
                            except Exception:
                                pass
                        elif fwd_axes is not None:
                            g_line = f"G 0 {' '.join(map(str, parsed_g))}" if parsed_g and parsed_g != last_fwd_g else None
                            if self._step_slew_and_send(dt_p, proxy_axes=fwd_axes, proxy_tuning=g_line) and g_line:
                                last_fwd_g = parsed_g
                finally:
                    sock.close()
                    with self.lock:
                        self.proxy_running = False
                        self.proxy_forward = False
                        self.proxy_preview_axes_u16 = None
                    self.log_wire("SYS", "FlyPT UDP proxy stopped")

            self._proxy_thread = threading.Thread(target=_run, daemon=True)
            self._proxy_thread.start()
            ready_evt.wait(timeout=2.0)
            if bind_err:
                raise RuntimeError(f"FlyPT proxy bind :{port} failed: {bind_err[0]}")

        self.broadcast_state()
        return {"ok": True, "running": self.proxy_running, "listen_port": self.proxy_listen_port}

    def _stop_proxy_unlocked(self) -> None:
        self._proxy_stop.set()
        if self._proxy_thread and self._proxy_thread.is_alive():
            self._proxy_thread.join(timeout=1.0)
        self._proxy_thread = None
        with self.lock:
            self.proxy_running = False
            self.proxy_forward = False
            self.proxy_preview_axes_u16 = None
            if self.power_state in ("LIFTED", "PAUSED"):
                self._hold_current_output_position()

    def stop_proxy(self) -> None:
        with self._proxy_lock:
            self._stop_proxy_unlocked()

    # -- Fibre v0.1 Hand-Spin Encoder Monitor (Read-Only) & Hardened Bench Calibration --

    def start_spin_monitor(self, board: str = "56", axis: str = "axis1") -> dict[str, Any]:
        if board not in EXPECTED_BOARD_SERIALS:
            raise ValueError(f"Invalid board: {board}")
        if axis not in ("axis0", "axis1"):
            raise ValueError(f"Invalid axis: {axis}")
        if not LEGACY_PY.exists():
            raise RuntimeError(f"Legacy ODrive 0.4.12 venv not found at {LEGACY_PY}")

        with self.lock:
            if self.cal_status["running"]:
                raise PermissionError("Cannot start Spin Monitor while 36A Fibre calibration is running")
        exp_sn = EXPECTED_BOARD_SERIALS[board]
        self.stop_spin_monitor()

        if self.transport == "cdc":
            self.configure_transport("sim")

        with self.lock:
            if self.cal_status["running"]:
                raise PermissionError("Cannot start Spin Monitor while 36A Fibre calibration is running")
            self.spin_board = board
            self.spin_axis = axis
            self.spin_data = {"status": "connecting"}
            self.spin_running = True

        script = (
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
        env = dict(os.environ)
        env["DYLD_LIBRARY_PATH"] = "/opt/homebrew/lib"
        with self._proc_lock:
            old_p = self._spin_proc
            if old_p is not None and old_p.poll() is None:
                try:
                    old_p.terminate()
                    old_p.wait(timeout=0.5)
                except Exception:
                    try:
                        old_p.kill()
                        old_p.wait(timeout=0.5)
                    except Exception:
                        pass
            proc = subprocess.Popen(
                [str(LEGACY_PY), "-c", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=env,
            )
            self._spin_proc = proc

        def _reader() -> None:
            assert proc.stdout is not None
            last_err = ""
            try:
                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line, parse_constant=_reject_nonfinite)
                        with self.lock:
                            self.spin_data = d
                    except (json.JSONDecodeError, ValueError):
                        last_err = line[-240:]
            finally:
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
                with self._proc_lock:
                    is_current = (self._spin_proc is proc)
                    if is_current:
                        self._spin_proc = None
                if is_current:
                    with self.lock:
                        if last_err and self.spin_running:
                            self.spin_data = {"status": "error", "error": last_err}
                        self.spin_running = False

        self._spin_thread = threading.Thread(target=_reader, daemon=True)
        self._spin_thread.start()
        return {"ok": True, "running": True}

    def stop_spin_monitor(self) -> None:
        with self._proc_lock:
            p = self._spin_proc
            self._spin_proc = None
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=1.0)
        with self.lock:
            self.spin_running = False

    def run_axis_calibration(self, board: str, axis: str, enable_startup: bool, confirmed_safe: bool) -> dict[str, Any]:
        if board not in EXPECTED_BOARD_SERIALS:
            raise ValueError(f"Invalid board: {board}")
        if axis not in ("axis0", "axis1"):
            raise ValueError(f"Invalid axis: {axis}")
        if not confirmed_safe:
            raise ValueError("Safety confirmation required (actuator must be detached, horizontal, extended >= 10 cm)")
        if not LEGACY_PY.exists():
            raise RuntimeError(f"Legacy ODrive 0.4.12 venv not found at {LEGACY_PY}")

        # Atomically reserve calibration slot & disarm ALL hardware transports under self.lock!
        with self._command("Calibration") as stop_seq, self.lock:
            if not self.detached_bench_mode:
                raise PermissionError(
                    "Blocked Calibration: Enable 'Detached Bench Mode' (Tab 1) first — calibration spins the motor shaft at 36A!"
                )
            if self.power_state in ("LIFTING", "LIFTED", "PAUSED", "PARKING"):
                raise PermissionError("Blocked Calibration: Wait until rig is fully PARKED before calibrating over USB Fibre.")
            self._require_rig_down("Calibration")
            if self.cal_status["running"]:
                raise RuntimeError("Calibration already in progress")
            self._tx_epoch += 1
            self.armed = False
            self.wave["mode"] = "off"
            self.streaming = False
            self.proxy_forward = False
            self.cal_status = {"running": True, "log": ["Preparing bench calibration..."], "result": None}
            self._last_heartbeat = time.monotonic()
            with self._proc_lock:
                start_gen = self._cal_gen

        try:
            self.stop_spin_monitor()
            # Release CDC handle cleanly WITHOUT clearing or re-enabling detached_bench_mode across an E-STOP!
            with self._command_lock, self.lock:
                self._refuse_if_stopped("Calibration", stop_seq)  # The E-STOP still needs the CDC handle
                if self.transport == "cdc":
                    with self._io_lock:
                        if self.cdc_fd is not None:
                            try:
                                os.close(self.cdc_fd)
                            except OSError:
                                pass
                            self.cdc_fd = None
                    self.transport = "sim"
                    self.armed = False

            exp_sn = EXPECTED_BOARD_SERIALS[board]
            sibling_axis = "axis0" if axis == "axis1" else "axis1"
            script = f"""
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
    except Exception:
        pass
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
    except Exception:
        pass
    raise
"""

            env = dict(os.environ)
            env["DYLD_LIBRARY_PATH"] = "/opt/homebrew/lib"
            # Re-verify interlocks & generation right before Popen so an E-STOP during setup cannot be bypassed!
            with self.lock:
                self._refuse_if_stopped("Calibration", stop_seq)
                with self._proc_lock:
                    if not self.detached_bench_mode or self.rig_raised() or self.power_state in ("LIFTING", "LIFTED", "PAUSED") or self._cal_gen != start_gen:
                        raise PermissionError("Calibration aborted before launch (E-STOP or bench mode cleared)")
                    self._cal_gen += 1
                    my_gen = self._cal_gen
                    proc = subprocess.Popen(
                        [str(LEGACY_PY), "-c", script],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        env=env,
                    )
                    self._cal_proc = proc
                    self._cal_board = board
                    self._cal_axis = axis
                self._last_heartbeat = time.monotonic()
        except Exception:
            with self.lock:
                self.cal_status["running"] = False
            raise

        def _cal_reader() -> None:
            assert proc.stdout is not None
            res_obj: dict[str, Any] = {"ok": False}
            for line in proc.stdout:
                line = line.rstrip()
                if line.startswith("RESULT:"):
                    try:
                        res_obj = json.loads(line[7:], parse_constant=_reject_nonfinite)
                    except (json.JSONDecodeError, ValueError):
                        pass
                else:
                    with self.lock:
                        self.cal_status["log"].append(line)
            rc = proc.wait()
            if rc != 0:
                res_obj = {"ok": False, "exit_code": rc}
            with self._proc_lock:
                if self._cal_proc is proc and self._cal_gen == my_gen:
                    self._cal_proc = None
                    self._cal_board = None
                    self._cal_axis = None
            with self.lock:
                if self.cal_status["result"] is None:
                    self.cal_status["result"] = res_obj
                self.cal_status["running"] = False

        threading.Thread(target=_cal_reader, daemon=True).start()
        return {"ok": True, "started": True}

    def shutdown(self) -> None:
        with self.lock:
            self._stop_event.set()  # Refuses every queued command except Disarm and E-STOP
            self._tx_epoch += 1
            self.armed = False
            self.wave["mode"] = "off"
            self.streaming = False
            self.proxy_forward = False
        if self._worker.is_alive():
            self._worker.join(timeout=1.0)
        self.stop_proxy()
        self._kill_fibre_procs()
        try:
            with self._command("Shutdown park") as stop_seq:
                if self.transport != "sim" and self.power_state in ("LIFTING", "LIFTED", "PAUSED"):
                    self._send_park_frames(stop_seq)
        except PermissionError as exc:
            self.log_wire("SYS", str(exc))
        deadline = time.monotonic() + 5.0
        while not self._close_handles(force=time.monotonic() > deadline):
            time.sleep(0.02)

    def _close_handles(self, force: bool) -> bool:
        """Close both links between commands. Returns False while an E-STOP still needs them, unless forced."""
        with self._command_lock, self.lock:
            if self._estops_running and not force:
                return False
            with self._io_lock:
                if self.cdc_fd is not None:
                    try:
                        os.close(self.cdc_fd)
                    except OSError:
                        pass
                    self.cdc_fd = None
                if self.udp_sock is not None:
                    try:
                        self.udp_sock.close()
                    except OSError:
                        pass
                    self.udp_sock = None
        return True


# ---------------------------------------------------------------------------
# Hardware Discovery Helper
# ---------------------------------------------------------------------------

def discover_hardware() -> dict[str, Any]:
    cdc_ports = sorted(glob.glob("/dev/cu.usbmodem*"))
    ifaces: list[dict[str, str]] = []
    try:
        out = subprocess.check_output(["ifconfig"], text=True, stderr=subprocess.DEVNULL)
        cur_if = ""
        for ln in out.splitlines():
            if not ln.startswith(("\t", " ")) and ":" in ln:
                cur_if = ln.split(":")[0]
            elif "inet " in ln and cur_if:
                m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", ln)
                if m and m.group(1) != "127.0.0.1":
                    ifaces.append({"iface": cur_if, "ip": m.group(1)})
    except Exception:
        pass
    return {
        "cdc_ports": cdc_ports,
        "interfaces": ifaces,
        "legacy_odrive_available": LEGACY_PY.exists(),
    }


# ---------------------------------------------------------------------------
# Quiet, CSRF-Hardened HTTP Server + SSE
# ---------------------------------------------------------------------------

RIG = RigController()
ALLOWED_HOSTS: set[str] = set()
ALLOWED_ORIGINS: set[str] = set()
ALLOW_REMOTE_UNSAFE = False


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

    def _check_host_origin_ctype(self, is_post: bool = False) -> bool:
        if not ALLOW_REMOTE_UNSAFE:
            host = (self.headers.get("Host") or "").strip().lower()
            if ALLOWED_HOSTS and host not in ALLOWED_HOSTS:
                self._send_json({"ok": False, "error": f"Forbidden Host header: {host}"}, status=403)
                return False
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin and ALLOWED_ORIGINS and origin not in ALLOWED_ORIGINS:
                self._send_json({"ok": False, "error": f"Forbidden cross-origin request: {origin}"}, status=403)
                return False
            sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sfs == "cross-site":
                self._send_json({"ok": False, "error": "Forbidden cross-site request"}, status=403)
                return False
        if is_post:
            if self.headers.get("Transfer-Encoding"):
                self._send_json({"ok": False, "error": "Transfer-Encoding not supported"}, status=411)
                return False
            ctype = (self.headers.get("Content-Type") or "").lower()
            if not ctype.startswith("application/json"):
                self._send_json({"ok": False, "error": "Content-Type must be application/json"}, status=415)
                return False
        return True

    def _has_valid_token(self) -> bool:
        tok = (self.headers.get("X-Dragonfly-Token") or "").strip()
        return secrets.compare_digest(tok, SESSION_TOKEN)

    def _send_json(self, obj: Any, status: int = 200) -> None:
        raw = json.dumps(obj, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _read_json(self) -> dict[str, Any]:
        cl_raw = self.headers.get("Content-Length", "0").strip()
        n = int(cl_raw)
        if n < 0 or n > MAX_POST_BYTES:
            raise OverflowError(f"Request body exceeds {MAX_POST_BYTES} bytes")
        if n == 0:
            return {}
        data = json.loads(self.rfile.read(n).decode("utf-8"), parse_constant=_reject_nonfinite)
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:
        if not self._check_host_origin_ctype(is_post=False):
            return
        path = urlparse(self.path).path

        if path == "/api/state":
            self._send_json(RIG.get_snapshot())
            return

        if path == "/api/discover":
            self._send_json(discover_hardware())
            return

        if path == "/api/events":
            too_many = False
            q: queue.Queue = queue.Queue(maxsize=4)
            with RIG.lock:
                if len(RIG.subscribers) >= 16:
                    too_many = True
                else:
                    RIG.subscribers.append(q)
            if too_many:
                self._send_json({"ok": False, "error": "Too many SSE subscribers"}, status=429)
                return
            try:
                self.connection.settimeout(None)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(f"data: {json.dumps(RIG.get_snapshot(), allow_nan=False)}\n\n".encode("utf-8"))
                self.wfile.flush()
                while not RIG._stop_event.is_set():
                    try:
                        snap = q.get(timeout=2.0)
                        self.wfile.write(f"data: {json.dumps(snap, allow_nan=False)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                with RIG.lock:
                    if q in RIG.subscribers:
                        RIG.subscribers.remove(q)
            return

        # Strict static allowlist (blocks GET /server.py and __pycache__)
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        if rel not in STATIC_ALLOWLIST:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        target = (GUI_DIR / rel).resolve()
        if not target.is_relative_to(GUI_DIR.resolve()) or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        mime = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
        }[target.suffix.lower()]
        data = target.read_bytes()
        if target == (GUI_DIR / "index.html").resolve():
            html_txt = data.decode("utf-8").replace(
                "</head>",
                f'  <meta name="df-token" content="{SESSION_TOKEN}">\n</head>',
                1,
            )
            data = html_txt.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_POST(self) -> None:
        if not self._check_host_origin_ctype(is_post=True):
            return
        path = urlparse(self.path).path
        try:
            body = self._read_json()

            # Fail-safe halt exception: local JSON E-STOP / Park is ALWAYS allowed even if an old tab has a stale token!
            is_failsafe_halt = (path == "/api/power" and body.get("action") in ("estop", "park"))
            if not is_failsafe_halt and not self._has_valid_token():
                self._send_json({"ok": False, "error": "Session token expired — refresh browser page"}, status=403)
                return

            if path == "/api/heartbeat":
                with RIG.lock:
                    RIG._last_heartbeat = time.monotonic()
                self._send_json({"ok": True})
                return

            if path == "/api/transport":
                if "mode" not in body:
                    raise ValueError("Missing required field: mode")
                res = RIG.configure_transport(
                    mode=str(body["mode"]),
                    udp_ip=body.get("udp_target_ip"),
                    udp_port=body.get("udp_port"),
                    udp_bind_ip=body.get("udp_bind_ip"),
                    cdc_port=body.get("cdc_port"),
                )
                self._send_json(res)
                return

            if path == "/api/safety":
                res = RIG.set_safety(
                    armed=body.get("armed"),
                    detached_bench_mode=body.get("detached_bench_mode"),
                    max_slew=body.get("max_slew_u16_per_sec"),
                )
                self._send_json(res)
                return

            if path == "/api/power":
                if "action" not in body:
                    raise ValueError("Missing required field: action")
                action = str(body["action"])
                try:
                    res = RIG.power_command(action)
                    self._send_json(res)
                except RuntimeError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
                return

            if path == "/api/pose":
                # Validate ALL fields BEFORE mutating any state!
                new_hz = _finite_float(body["stream_hz"], 15.0, 60.0, "stream_hz") if "stream_hz" in body else None
                new_pose: dict[str, float] = {}
                for k, (lo, hi) in POSE_LIMITS.items():
                    if k in body:
                        new_pose[k] = _finite_float(body[k], lo, hi, k)
                want_stream = None
                if "streaming" in body:
                    if not isinstance(body["streaming"], bool):
                        raise ValueError("streaming must be a boolean")
                    want_stream = body["streaming"]
                with RIG.lock:
                    if RIG.transport != "sim" and RIG.power_state in ("LIFTING", "PAUSED", "PARKING"):
                        raise PermissionError(f"Cannot modify pose while rig is {RIG.power_state} — wait for settle or park/resume first.")
                    if RIG.transport != "sim" and not RIG.armed and RIG.power_state == "LIFTED":
                        raise PermissionError("Hardware is DISARMED while lifted — park or arm before changing pose.")
                    if want_stream is True:
                        RIG.require_motion_armed("Continuous Streaming")
                        if RIG.power_state != "LIFTED":
                            raise ValueError("Rig must be LIFTED (P3 complete) before enabling streaming.")
                    if want_stream is not None:
                        RIG.streaming = want_stream
                    if new_hz is not None:
                        RIG.stream_hz = new_hz
                    if new_pose:
                        RIG.pose.update(new_pose)
                        RIG.wave["mode"] = "off"
                        RIG.axis_override = False
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/axes":
                vals = body.get("axes_u16")
                if not isinstance(vals, list) or len(vals) != 6:
                    raise ValueError("axes_u16 must be a list of exactly 6 integers (0..65535)")
                clean_vals = [_finite_int(v, 0, 65535, f"axis[{i}]") for i, v in enumerate(vals)]
                with RIG.lock:
                    RIG.require_bench_mode_if_hw("Direct Individual Axis Override")
                    if RIG.transport != "sim" and RIG.power_state in ("LIFTING", "PAUSED", "PARKING"):
                        raise PermissionError(f"Cannot modify raw axes while rig is {RIG.power_state}.")
                    RIG.wave["mode"] = "off"
                    RIG.axis_override = True
                    RIG.target_axes_u16 = clean_vals
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/tuning":
                # Validate ALL fields BEFORE mutating any state!
                updates: dict[str, int] = {}
                for k in ("vel_limit", "accel", "gain", "response", "rpm_gain", "travel"):
                    if k in body:
                        lo = 0 if k == "rpm_gain" else (20 if k == "travel" else 10)
                        updates[k] = _finite_int(body[k], lo, 100, k)
                with RIG.lock:
                    if "travel" in updates and RIG.transport != "sim" and RIG.rig_raised():
                        if updates["travel"] != RIG.tuning["travel"]:
                            raise PermissionError(
                                "Blocked Travel Scale change while elevated/descending: changing travel scale instantaneously steps "
                                "physical height! Wait until PARKED first."
                            )
                    RIG.tuning.update(updates)
                RIG.push_tuning()
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/tactile":
                new_rpm = _finite_int(body["rpm"], 0, 18000, "rpm") if "rpm" in body else None
                new_thr = _finite_float(body["throttle"], 0.0, 1.0, "throttle") if "throttle" in body else None
                new_bumps = None
                if "bumps" in body:
                    bumps = body["bumps"]
                    if not isinstance(bumps, list) or len(bumps) != 4:
                        raise ValueError("bumps must be a list of exactly 4 numbers")
                    new_bumps = [_finite_float(x, -10.0, 10.0, f"bump[{i}]") for i, x in enumerate(bumps)]
                with RIG.lock:
                    if new_rpm is not None:
                        RIG.tactile["rpm"] = new_rpm
                    if new_thr is not None:
                        RIG.tactile["throttle"] = new_thr
                    if new_bumps is not None:
                        RIG.tactile["bumps"] = new_bumps
                RIG.push_tactile()
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/test_move":
                motor = _finite_int(body.get("motor", 0), 0, 1, "motor")
                # Firmware 0x0802169c: pos is 16-bit (0..65535), speed is motor RPM (capped <= 3000 RPM)
                pos = _finite_float(body.get("pos", 0.0), 0.0, 40000.0, "pos")
                speed = _finite_float(body.get("speed", 500.0), 100.0, 3000.0, "speed")
                with RIG.lock:
                    RIG.require_bench_mode_if_hw("Single-Motor x Move")
                    if RIG.transport == "udp":
                        raise PermissionError("Blocked 'x' over UDP: broadcast 'x' would move 3 boards simultaneously! Switch to USB CDC.")
                    RIG.require_rig_down_if_hw("Single-Motor x Move")
                    RIG._bench_move_until = time.monotonic() + 10.0
                    epoch = RIG._tx_epoch
                self._send_json({"ok": True, "replies": RIG.send_console(f"x {motor} {pos:.1f} {speed:.1f}", epoch)})
                return

            if path == "/api/wave":
                mode = str(body.get("mode", "off"))
                allowed_waves = {"off", "heave_sine", "roll_rock", "pitch_nod", "circle_orbit", "axis_sweep"}
                if mode not in allowed_waves:
                    raise ValueError(f"Unknown wave mode: {mode}")
                amp = _finite_float(body["amplitude"], 0.05, 1.0, "amplitude") if "amplitude" in body else None
                freq = _finite_float(body["freq_hz"], 0.05, 1.0, "freq_hz") if "freq_hz" in body else None
                with RIG.lock:
                    if mode != "off":
                        RIG.require_motion_armed(f"Wave '{mode}'")
                        if RIG.power_state != "LIFTED":
                            raise ValueError("Rig must be LIFTED (P3 complete) before starting a wave.")
                        if mode == "axis_sweep":
                            RIG.require_bench_mode_if_hw("Axis 1-6 Sweep")
                    prev_mode = RIG.wave["mode"]
                    RIG.wave["mode"] = mode
                    if amp is not None:
                        RIG.wave["amplitude"] = amp
                    if freq is not None:
                        RIG.wave["freq_hz"] = freq
                    if prev_mode != mode:
                        RIG.wave["t0"] = time.monotonic()
                        RIG.wave["phase"] = 0.0
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/query":
                cmd = _validate_ascii_line(str(body.get("cmd", "")))
                lead = cmd[:1].upper()
                with RIG.lock:
                    if cmd not in READONLY_QUERY_ALLOWLIST:
                        RIG.require_bench_mode_if_hw(f"Raw mutating command '{cmd}'")
                        if lead == "P":
                            raise PermissionError("Use the topbar Power buttons instead of raw 'P' commands so power state & lockout stay synced.")
                        if lead == "A":
                            raise PermissionError("Blocked raw 'A' command in console (bypasses power-state, slew-rate, and travel guards). Use Pose/Axis sliders.")
                        if lead == "X" and RIG.transport == "udp":
                            raise PermissionError("Blocked raw 'x' over UDP: broadcast 'x' would affect 3 boards at once!")
                        # x cancels a P 2 descent and overwrites vel_limit, C 3 calibrates at 36A, C 4 rewrites the travel limit
                        if lead in ("X", "C"):
                            RIG.require_rig_down_if_hw(f"Raw '{lead}'")
                        if lead == "G" and RIG.transport != "sim" and RIG.rig_raised():
                            raise PermissionError("Blocked raw 'G' while rig is elevated/descending (bypasses Travel Scale & vdiv guards). Use Tab 2 when PARKED.")
                    epoch = None if cmd in READONLY_QUERY_ALLOWLIST else RIG._tx_epoch
                self._send_json({"ok": True, "replies": RIG.send_console(cmd, epoch)})
                return

            if path == "/api/proxy":
                if body.get("enabled"):
                    res = RIG.start_proxy(
                        listen_port=body.get("listen_port", 20109),
                        forward=bool(body.get("forward", False)),
                        scale=body.get("scale", 0.5),
                    )
                    self._send_json(res)
                else:
                    RIG.stop_proxy()
                    RIG.broadcast_state()
                    self._send_json({"ok": True, "running": False})
                return

            if path == "/api/calibration/spin":
                if body.get("enabled"):
                    res = RIG.start_spin_monitor(
                        board=str(body.get("board", "56")),
                        axis=str(body.get("axis", "axis1")),
                    )
                    self._send_json(res)
                else:
                    RIG.stop_spin_monitor()
                    RIG.broadcast_state()
                    self._send_json({"ok": True, "running": False})
                return

            if path == "/api/calibration/run":
                res = RIG.run_axis_calibration(
                    board=str(body.get("board", "56")),
                    axis=str(body.get("axis", "axis1")),
                    enable_startup=bool(body.get("enable_startup", False)),
                    confirmed_safe=bool(body.get("confirmed_safe", False)),
                )
                self._send_json(res)
                return

            self._send_json({"ok": False, "error": f"Unknown endpoint {path}"}, status=404)
        except PermissionError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=403)
        except OverflowError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=413)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)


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

    hosts = {f"127.0.0.1:{args.port}", f"localhost:{args.port}", f"[::1]:{args.port}", f"{args.host}:{args.port}"}
    origins = {f"http://127.0.0.1:{args.port}", f"http://localhost:{args.port}", f"http://[::1]:{args.port}", f"http://{args.host}:{args.port}"}
    if args.port == 80:
        hosts.update({"127.0.0.1", "localhost", "[::1]", args.host})
        origins.update({"http://127.0.0.1", "http://localhost", "http://[::1]", f"http://{args.host}"})
    ALLOWED_HOSTS.update(hosts)
    ALLOWED_ORIGINS.update(origins)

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
