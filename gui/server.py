#!/usr/bin/env python3
"""
Dragonfly Mission Control — Adversarial-Hardened Local Web GUI Backend for the Insecta Tech Dragonfly 6-DOF Rig.

Hardware safety & security interlocks enforced in the backend (independent of browser UI):
  1. CSRF & DNS-rebinding defense: per-boot random X-Dragonfly-Token, strict Host/Origin/Content-Type checks,
     localhost-only default bind, 64 KB request cap, and strict path containment.
  2. Strict finite-number validation: rejects NaN/Infinity/-Infinity everywhere (prevents max-clamping bugs).
  3. Master ARM interlock: hardware starts DISARMED on transport switch, E-STOP, or watchdog trip.
  4. P3 Lift settling lockout (LIFTING -> LIFTED after 6 s on real hardware) prevents A-frames interrupting
     deadstop homing; P0 Resume is strictly forbidden from PARKED/ESTOPPED (prevents step-jump slams).
  5. Mandatory slew-rate limiter (no dt floor) + uniform rigid-body IK boundary rollback + 30 deg U-joint check.
  6. Detached Bench Mode lock: blocks single-axis /api/axes, axis_sweep, single-motor 'x' (CDC-only),
     raw non-readonly /api/query, and Fibre calibration unless ARMED + Detached Bench Mode are active.
  7. Lock-free / fast E-STOP: flushes CDC output buffer, kills active calibration/spin subprocesses, disarms,
     transmits 5x spaced stop frames, and returns HTTP 500 alarm if TX fails.
  8. Active client heartbeat dead-man watchdog (2.5 s): trips if browser freezes or disconnects while rig is
     armed/lifted/proxying, disarming and transmitting 5x stop frames.
  9. FlyPT UDP proxy caps incoming tuning gains by GUI safe tuning, blocks remote P3 lift, and requires LIFTED.
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import queue
import re
import secrets
import select
import signal
import socket
import subprocess
import sys
import termios
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
GUI_DIR = Path(__file__).resolve().parent
LEGACY_PY = Path("/tmp/odrive04-venv/bin/python3.11")

READONLY_QUERY_ALLOWLIST = {"c8", "C 8 0", "C 8 1", "C 7 0", "C 7 1"}
EXPECTED_BOARD_SERIALS = {
    "12": 0x0000205135853056,
    "34": 0x0000207C35853056,
    "56": 0x0000207835843056,
}

# Per-process CSRF session token injected into index.html (blocks cross-origin browser tab attacks)
SESSION_TOKEN = secrets.token_urlsafe(32)
MAX_POST_BYTES = 65536


# ---------------------------------------------------------------------------
# Strict Input Validation Helpers (Reject NaN / Infinity / Control Chars)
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
    if len(clean) > 200:
        raise ValueError("Command too long")
    return clean


# ---------------------------------------------------------------------------
# Exact 6-DOF Stewart Platform Inverse Kinematics (Base.png + Platform.png)
# Coordinate frame: +X = Right, +Y = Forward (Dash / Power Socket), +Z = Up
# Unified Track A trav_upper_lim = 140,000 counts -> 512.70 mm full stroke (+/- 256.35 mm)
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
    """
    Match Base.png and Platform.png exactly:
      Base arms (CW around +Y = 90 deg Forward / Power Socket):
        Front (+90 deg):      Axis 1 (left, 90+a),   Axis 2 (right, 90-a)
        Rear-Right (-30 deg): Axis 3 (front, -30+a), Axis 4 (rear, -30-a)
        Rear-Left (-150 deg): Axis 5 (rear, -150+a), Axis 6 (front, -150-a)
      Platform mounts (rotated 60 deg):
        Front-Left Wing (+150 deg):  Axis 1 (150-b), Axis 6 (150+b)
        Front-Right Wing (+30 deg):  Axis 2 (30+b),  Axis 3 (30-b)
        Rear Tail (-90 deg):         Axis 4 (-90+b), Axis 5 (-90-b)
    """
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
FULL_STROKE_MM = (140000.0 / 4096.0) * 15.0  # 512.695 mm (matches unified Track A trav_upper_lim=140000)
HALF_STROKE_MM = FULL_STROKE_MM * 0.5        # 256.348 mm
MIN_ELEVATION_DEG = 30.0                     # Matches DragonFly.Mover singularity / U-joint protection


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
    rx = math.radians(pitch_deg)  # +pitch lifts +Y (nose up)
    ry = math.radians(roll_deg)   # +roll drops +X (right down)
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
        # Check stroke margin (keep 5% cushion from physical deadstop) AND U-joint elevation >= 30 deg
        if norm < 0.05 or norm > 0.95 or length < 1.0 or (dz / length) < sin_min_elev:
            valid = False
        lengths_mm.append(round(length, 2))
        norms.append(norm)

    return lengths_mm, norms, plat_world, valid


def compute_ik(pose: dict[str, float]) -> dict[str, Any]:
    """
    Rigid-body inverse kinematics with uniform workspace boundary rollback:
    If any leg exceeds [5%, 95%] stroke or violates the 30 deg U-joint angle, the ENTIRE
    6-DOF pose is uniformly scaled back to the workspace boundary so all 6 legs remain
    kinematically consistent (no single-leg independent clamping that can bind U-joints).
    """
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
            return {
                "type": "config_dump",
                "pole_pairs": int(vals[0]),
                "cpr": int(vals[1]),
                "calibrated_flag": int(vals[2]),
                "use_index": int(vals[3]),
                "ov_trip_v": int(vals[4]),
                "pitch_mm": int(vals[5]),
                "current_peak_a": int(vals[6]),
                "ratio": float(vals[7]),
                "dead_current_a": int(vals[8]),
                "dead_lift_counts": int(vals[9]),
                "startup_idx": int(vals[10]),
                "startup_cl": int(vals[11]),
                "drive_id_idx": did_idx,
                "drive_id": did,
                "stroke_mm": int(vals[13]),
                "warnings": warnings,
            }
        except (ValueError, IndexError, OverflowError):
            return None
    if tag == "T1000" and len(parts) >= 10:
        return {"type": "status", "fields": parts[3:]}
    if tag == "T1010" and len(parts) >= 6:
        return {"type": "move_echo", "axis": parts[3], "pos": parts[4], "vel": parts[5]}
    return {"type": "raw", "line": line}


# ---------------------------------------------------------------------------
# Hardware Controller With Adversarial Safety Interlocks
# ---------------------------------------------------------------------------

class RigController:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._proxy_lock = threading.Lock()
        self._proc_lock = threading.Lock()

        self.transport = "sim"  # sim | udp | cdc
        self.armed = False
        self.detached_bench_mode = False
        self.max_slew_u16_per_sec = 10000.0  # ~78 mm/s max ramp rate

        self.udp_target_ip = "255.255.255.255"
        self.udp_port = 20108
        self.udp_bind_ip = "0.0.0.0"
        self.cdc_port = ""
        self.cdc_fd: int | None = None
        self.udp_sock: socket.socket | None = None

        self.power_state = "PARKED"  # PARKED | LIFTING | LIFTED | PAUSED | ESTOPPED
        self.lift_ready_at = 0.0     # Lockout timestamp while P3 deadstop homing/lift runs
        self.pose = {"surge": 0.0, "sway": 0.0, "heave": 0.0, "roll": 0.0, "pitch": 0.0, "yaw": 0.0}
        self.axis_override = False
        self.target_axes_u16 = [32767] * 6
        self.output_axes_u16 = [32767.0] * 6
        self.tuning = {
            "vel_limit": 40,
            "accel": 40,
            "gain": 50,
            "response": 50,
            "rpm_gain": 0,
            "travel": 40,
        }
        self.tactile = {"rpm": 0, "throttle": 0.0, "bumps": [0.0, 0.0, 0.0, 0.0]}
        self.stream_hz = 20.0
        self.streaming = False

        self.wave = {"mode": "off", "amplitude": 0.30, "freq_hz": 0.30, "t0": 0.0, "phase": 0.0}
        self.wire_log: list[dict[str, Any]] = []
        self.last_parsed: dict[str, Any] = {}
        self.safety_warnings: list[str] = []

        # FlyPT Mover UDP proxy
        self.proxy_running = False
        self.proxy_listen_port = 20109
        self.proxy_forward = False
        self.proxy_scale = 0.5
        self.proxy_packets = 0
        self.proxy_last_frame = ""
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
        self.cal_status: dict[str, Any] = {"running": False, "log": [], "result": None}

        # SSE subscribers & active client heartbeat dead-man watchdog
        self.subscribers: list[queue.Queue] = []
        self._last_heartbeat = time.monotonic()

        self._stop_event = threading.Event()
        self._worker = threading.Thread(target=self._loop, daemon=True)
        self._worker.start()

    # -- Safety Interlock Helpers --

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

    def _reset_pose_to_center(self) -> None:
        self.pose = {"surge": 0.0, "sway": 0.0, "heave": 0.0, "roll": 0.0, "pitch": 0.0, "yaw": 0.0}
        self.axis_override = False
        self.target_axes_u16 = [32767] * 6
        self.output_axes_u16 = [32767.0] * 6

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
            if self.power_state in ("PARKED", "ESTOPPED") and self.transport != "sim":
                shown_axes = [0] * 6
            elif self.power_state in ("LIFTED", "LIFTING", "PAUSED"):
                shown_axes = out_int
            else:
                shown_axes = tgt

            lift_rem = max(0.0, round(self.lift_ready_at - time.monotonic(), 1)) if self.power_state == "LIFTING" else 0.0
            warnings = list(self.safety_warnings)
            if self.transport == "udp" and self.udp_bind_ip == "0.0.0.0" and self.udp_target_ip == "255.255.255.255":
                warnings.append("macOS 0.0.0.0 -> 255.255.255.255 routes via Wi-Fi! Select your Ethernet interface (en6) in Tab 4.")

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

    # -- Transport Management --

    def _close_io_handles(self) -> None:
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

    def configure_transport(self, mode: str, udp_ip: str | None = None, udp_port: int | None = None,
                            udp_bind_ip: str | None = None, cdc_port: str | None = None) -> dict[str, Any]:
        if mode not in ("sim", "udp", "cdc"):
            raise ValueError(f"Invalid transport mode: {mode}")

        # If currently lifted/paused on real hardware, safely park BEFORE closing the existing link!
        with self.lock:
            was_live_hw = self.transport != "sim" and self.power_state in ("LIFTING", "LIFTED", "PAUSED")
            old_cmd = "P 2" if self.transport == "cdc" else "P2"
        if was_live_hw:
            for i in range(3):
                self.send_raw(old_cmd, quiet=(i > 0))
                time.sleep(0.03)
            self.log_wire("SYS", "Auto-sent 3x Park before closing previous hardware transport")

        # Validate & open new transport BEFORE mutating self.transport
        new_udp_ip = (udp_ip or self.udp_target_ip).strip()
        new_udp_port = _finite_int(udp_port if udp_port is not None else self.udp_port, 1, 65535, "udp_port")
        new_udp_bind = (udp_bind_ip if udp_bind_ip is not None else self.udp_bind_ip).strip() or "0.0.0.0"
        new_cdc_port = (cdc_port if cdc_port is not None else self.cdc_port).strip()

        new_sock: socket.socket | None = None
        new_fd: int | None = None

        if mode == "udp":
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((new_udp_bind, 0))
                sock.setblocking(False)
                new_sock = sock
            except OSError:
                sock.close()
                raise
        elif mode == "cdc":
            if not new_cdc_port:
                ports = sorted(glob.glob("/dev/cu.usbmodem*"))
                if not ports:
                    raise RuntimeError("No /dev/cu.usbmodem* device found")
                new_cdc_port = ports[0]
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

        self._close_io_handles()
        with self.lock:
            self.armed = False
            self.detached_bench_mode = False
            self.wave["mode"] = "off"
            self.streaming = False
            self.proxy_forward = False
            self.power_state = "PARKED"
            self._reset_pose_to_center()
            self.transport = mode
            self.udp_target_ip = new_udp_ip
            self.udp_port = new_udp_port
            self.udp_bind_ip = new_udp_bind
            self.cdc_port = new_cdc_port
            with self._io_lock:
                self.udp_sock = new_sock
                self.cdc_fd = new_fd

            if mode == "udp":
                self.log_wire("SYS", f"UDP ready (DISARMED) -> {self.udp_target_ip}:{self.udp_port} (bind {self.udp_bind_ip})")
            elif mode == "cdc":
                self.log_wire("SYS", f"USB CDC open (DISARMED, read-only until armed) -> {self.cdc_port}")
            else:
                self.log_wire("SYS", "Simulation / Dry-Run mode active (no hardware output)")
        self.broadcast_state()
        return {"ok": True, "transport": self.transport, "armed": self.armed, "cdc_port": self.cdc_port}

    def set_safety(self, armed: bool | None = None, detached_bench_mode: bool | None = None,
                   max_slew: float | None = None) -> dict[str, Any]:
        with self.lock:
            if armed is not None:
                want_arm = bool(armed)
                if want_arm and self.transport == "sim":
                    raise ValueError("Switch transport to UDP or USB CDC before arming hardware")
                self.armed = want_arm
                if not self.armed:
                    self.wave["mode"] = "off"
                    self.streaming = False
                    self.proxy_forward = False
                    self.detached_bench_mode = False
                    self.axis_override = False
                else:
                    # Sync target to current output so re-arming NEVER causes uncommanded jump
                    self.axis_override = False
                    self._last_heartbeat = time.monotonic()
                    if self.power_state == "LIFTED":
                        self.target_axes_u16 = [int(round(v)) for v in self.output_axes_u16]
                self.log_wire("SYS", f"Hardware output {'ARMED' if self.armed else 'DISARMED'}")

            if detached_bench_mode is not None:
                want_bench = bool(detached_bench_mode)
                self.detached_bench_mode = want_bench
                if not want_bench:
                    # Prevent lingering single-axis override from continuing to slew an assembled rig!
                    self.axis_override = False
                    self.target_axes_u16 = compute_ik(self.pose)["u16"]
                self.log_wire("SYS", f"Detached Bench Mode: {'ON' if self.detached_bench_mode else 'OFF'}")

            if max_slew is not None:
                self.max_slew_u16_per_sec = _finite_float(max_slew, 2000.0, 25000.0, "max_slew_u16_per_sec")
        self.broadcast_state()
        return {
            "ok": True,
            "armed": self.armed,
            "detached_bench_mode": self.detached_bench_mode,
            "max_slew_u16_per_sec": self.max_slew_u16_per_sec,
        }

    def _write_all_cdc(self, fd: int, payload: bytes, flush_first: bool = False) -> None:
        if flush_first:
            try:
                termios.tcflush(fd, termios.TCOFLUSH)
            except OSError:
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
            n = os.write(fd, view[sent:])
            if n <= 0:
                raise OSError("CDC short write")
            sent += n

    def send_raw(self, line: str, expect_reply: bool = False, quiet: bool = False,
                 flush_cdc: bool = False) -> tuple[bool, list[str]]:
        """
        Send one CR-terminated ASCII command over active transport.
        Does NOT hold self.lock across blocking sleep/select so E-STOP is never starved.
        Returns (tx_ok, replies).
        """
        clean = _validate_ascii_line(line)
        payload = (clean + "\r").encode("ascii")
        replies: list[str] = []

        with self.lock:
            tr = self.transport
            udp_dest = (self.udp_target_ip, self.udp_port)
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
            with self._io_lock:
                sock = self.udp_sock
                if sock is None:
                    self.log_wire("ERR", "UDP socket is not open")
                    return False, replies
                try:
                    sock.sendto(payload, udp_dest)
                except OSError as exc:
                    self.log_wire("ERR", f"UDP send failed: {exc}")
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
            with self._io_lock:
                fd = self.cdc_fd
                if fd is None:
                    self.log_wire("ERR", "USB CDC port is not open")
                    return False, replies
                try:
                    self._write_all_cdc(fd, payload, flush_first=flush_cdc)
                except OSError as exc:
                    self.log_wire("ERR", f"CDC write failed: {exc}")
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

    # -- Subprocess Kill Helpers (Used by E-STOP & Shutdown) --

    def _kill_fibre_procs(self) -> bool:
        killed_cal = False
        with self._proc_lock:
            for attr in ("_spin_proc", "_cal_proc"):
                p = getattr(self, attr)
                if p is not None and p.poll() is None:
                    if attr == "_cal_proc":
                        killed_cal = True
                    try:
                        p.terminate()
                        p.wait(timeout=0.5)
                    except Exception:
                        try:
                            p.kill()
                        except Exception:
                            pass
                setattr(self, attr, None)
        with self.lock:
            self.spin_running = False
            if killed_cal:
                self.cal_status["running"] = False
                self.cal_status["log"].append("ABORTED BY E-STOP — commanding ODrive axes to IDLE!")
                self.cal_status["result"] = {"ok": False, "aborted": True}
        if killed_cal and LEGACY_PY.exists():
            # Best-effort fast idle command over Fibre USB in background
            env = dict(os.environ)
            env["DYLD_LIBRARY_PATH"] = "/opt/homebrew/lib"
            idle_script = (
                "import odrive\n"
                "o = odrive.find_any(timeout=4)\n"
                "o.axis0.requested_state = 1\n"
                "o.axis1.requested_state = 1\n"
            )
            try:
                subprocess.Popen([str(LEGACY_PY), "-c", idle_script], env=env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
        return killed_cal

    # -- High-level Insecta Power Commands --

    def power_command(self, action: str) -> dict[str, Any]:
        if action == "estop":
            # Immediate disarm + kill waves/streaming/proxy + kill Fibre cal/spin + 5x redundant stop
            with self.lock:
                self.armed = False
                self.detached_bench_mode = False
                self.wave["mode"] = "off"
                self.streaming = False
                self.proxy_forward = False
                self.power_state = "ESTOPPED"
                self._reset_pose_to_center()
                tr = self.transport
            self._kill_fibre_procs()

            cmd = "P 1" if tr == "cdc" else "P2"
            tx_successes = 0
            for i in range(5):
                ok, _ = self.send_raw(cmd, quiet=(i > 0), flush_cdc=(i == 0 and tr == "cdc"))
                if ok:
                    tx_successes += 1
                if tr != "sim":
                    time.sleep(0.03)
            if tr != "sim" and tx_successes == 0:
                self.log_wire("ERR", "E-STOP TX FAILED (0/5 sent) — HIT PHYSICAL AC CUTOFF IMMEDIATELY!")
                self.broadcast_state()
                raise RuntimeError("SOFTWARE E-STOP TX FAILED — HIT PHYSICAL AC CUTOFF IMMEDIATELY!")
            self.log_wire("SYS", f"E-STOP EXECUTED ({tx_successes}/5 stop frames sent, hardware DISARMED)")
            self.broadcast_state()
            return {"ok": True, "power_state": "ESTOPPED", "armed": False, "tx_sent": tx_successes}

        if action == "park":
            with self.lock:
                self.wave["mode"] = "off"
                self.streaming = False
                self.proxy_forward = False
                self.power_state = "PARKED"
                self._reset_pose_to_center()
                tr = self.transport
            cmd = "P 2" if tr == "cdc" else "P2"
            tx_ok_any = False
            for i in range(3):
                ok, _ = self.send_raw(cmd, quiet=(i > 0))
                tx_ok_any = tx_ok_any or ok
                if tr != "sim":
                    time.sleep(0.03)
            self.broadcast_state()
            if tr != "sim" and not tx_ok_any:
                raise RuntimeError("Park TX failed — verify transport or use physical AC cutoff")
            return {"ok": True, "power_state": "PARKED", "armed": self.armed}

        if action == "pause":
            with self.lock:
                self.wave["mode"] = "off"
                self.streaming = False
                self.proxy_forward = False
                tr = self.transport
                if self.power_state in ("LIFTED", "LIFTING"):
                    self.power_state = "PAUSED"
            # On CDC, P 1 is verified firmware freeze; on UDP, halting outgoing A frames holds current pose safely
            if tr == "cdc":
                self.send_raw("P 1", flush_cdc=True)
            else:
                self.log_wire("SYS", "PAUSED (motion stream frozen at current setpoint; P2 Park to retract)")
            self.broadcast_state()
            return {"ok": True, "power_state": self.power_state, "armed": self.armed}

        if action == "lift":
            with self.lock:
                self.require_motion_armed("P3 Lift")
                self.wave["mode"] = "off"
                self.streaming = False
                self.proxy_forward = False
                self._reset_pose_to_center()
                tr = self.transport
                if tr == "sim":
                    self.power_state = "LIFTED"
                    self.lift_ready_at = 0.0
                else:
                    # 6-second settling lockout prevents A-frames interrupting P3 deadstop homing & lift
                    self.power_state = "LIFTING"
                    self.lift_ready_at = time.monotonic() + 6.0
            cmd = "P 3" if tr == "cdc" else "P3"
            ok, _ = self.send_raw(cmd)
            if not ok:
                with self.lock:
                    self.power_state = "PARKED"
                    self.lift_ready_at = 0.0
                self.broadcast_state()
                raise RuntimeError("P3 Lift TX failed")
            self.broadcast_state()
            return {"ok": True, "power_state": self.power_state, "armed": self.armed}

        if action == "resume":
            with self.lock:
                self.require_motion_armed("P0 Resume")
                if self.power_state != "PAUSED":
                    raise ValueError("Can only resume from PAUSED state; use P3 Lift from PARKED or ESTOPPED")
                self.power_state = "LIFTED"
                tr = self.transport
            if tr == "cdc":
                self.send_raw("P 0")
            else:
                self.log_wire("SYS", "RESUMED motion output from current setpoint")
            self.broadcast_state()
            return {"ok": True, "power_state": self.power_state, "armed": self.armed}

        raise ValueError(f"Unknown power action: {action}")

    def _build_udp_a_frame(self, axes: list[int]) -> str:
        t = self.tuning
        tac = self.tactile
        rpm14 = max(0, min(16383, int(tac["rpm"])))
        acc100 = max(0, min(100, int(round(tac["throttle"] * 100.0))))
        return (
            f"A {axes[0]} {axes[1]} {axes[2]} {axes[3]} {axes[4]} {axes[5]} "
            f"{rpm14} {acc100} {int(t['vel_limit'])} {int(t['accel'])} "
            f"{int(t['gain'])} {int(t['response'])} {int(t['rpm_gain'])} {int(t['travel'])}"
        )

    def _step_slew_and_send(self, dt: float, quiet: bool = True) -> None:
        with self.lock:
            if self.power_state != "LIFTED":
                return
            if self.transport != "sim" and not self.armed:
                return
            target = list(self.target_axes_u16) if self.axis_override else compute_ik(self.pose)["u16"]
            dt_c = max(0.0, min(0.2, dt))
            max_step = self.max_slew_u16_per_sec * dt_c
            for i in range(6):
                diff = float(target[i]) - self.output_axes_u16[i]
                if abs(diff) <= max_step:
                    self.output_axes_u16[i] = float(target[i])
                else:
                    self.output_axes_u16[i] += math.copysign(max_step, diff)
            axes = [max(0, min(65535, int(round(v)))) for v in self.output_axes_u16]
            tr = self.transport
            frame = self._build_udp_a_frame(axes) if tr in ("udp", "sim") else ""

        if tr in ("udp", "sim"):
            self.send_raw(frame, expect_reply=False, quiet=quiet)
        elif tr == "cdc":
            for idx, val in enumerate(axes, start=1):
                self.send_raw(f"A {idx} {val}", expect_reply=False, quiet=quiet)

    def push_tuning(self) -> None:
        with self.lock:
            if self.transport != "sim" and not self.armed:
                return
            tr = self.transport
            t = dict(self.tuning)
            lifted = self.power_state == "LIFTED"
            axes = [max(0, min(65535, int(round(v)))) for v in self.output_axes_u16]
            udp_frame = self._build_udp_a_frame(axes) if lifted and tr == "udp" else ""
        if tr == "cdc":
            cmd = f"G 0 {t['vel_limit']} {t['accel']} {t['gain']} {t['response']} {t['rpm_gain']} {t['travel']}"
            self.send_raw(cmd)
        elif udp_frame:
            self.send_raw(udp_frame, quiet=False)

    def push_tactile(self) -> None:
        with self.lock:
            if self.transport != "sim" and not self.armed:
                return
            tr = self.transport
            tac = {"rpm": self.tactile["rpm"], "throttle": self.tactile["throttle"], "bumps": list(self.tactile["bumps"])}
            lifted = self.power_state == "LIFTED"
            axes = [max(0, min(65535, int(round(v)))) for v in self.output_axes_u16]
            udp_frame = self._build_udp_a_frame(axes) if lifted and tr == "udp" else ""
        if tr == "cdc":
            self.send_raw(f"T 48 {tac['rpm']} 0 0 0")
            self.send_raw(f"E2 {tac['throttle']:.3f}")
            b = tac["bumps"]
            self.send_raw(f"T 100 {b[0]:.3f} {b[1]:.3f} {b[2]:.3f} {b[3]:.3f}")
        elif udp_frame:
            self.send_raw(udp_frame, quiet=False)

    # -- Background Loop (Heartbeat Watchdog + P3 Lockout + Phase-Continuous Waves + Slew Limiter) --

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

                with self.lock:
                    # Transition LIFTING -> LIFTED after P3 settling lockout completes
                    if self.power_state == "LIFTING" and now >= self.lift_ready_at:
                        self.power_state = "LIFTED"
                        self.log_wire("SYS", "P3 Lift settling complete -> LIFTED (live motion unlocked)")

                    # Dead-Man Watchdog: requires active SSE + recent JS heartbeat while armed/lifted/proxying
                    active_hw = self.transport != "sim" and self.armed and (
                        self.power_state in ("LIFTING", "LIFTED") or self.proxy_forward or self.wave["mode"] != "off" or self.streaming
                    )
                    if active_hw and ((not self.subscribers) or (now - self._last_heartbeat) > 2.5):
                        trip_watchdog = True

                    mode = self.wave["mode"]
                    if not trip_watchdog and mode != "off" and self.power_state == "LIFTED":
                        dt_wave = now - self.wave["t0"]
                        # 1.5 s soft-start envelope + phase-continuous accumulator (zero snaps on freq change)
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
                    elif not trip_watchdog and self.streaming and self.power_state == "LIFTED":
                        should_stream = True
                    elif not trip_watchdog and self.power_state == "LIFTED" and (self.transport == "sim" or self.armed):
                        tgt = list(self.target_axes_u16) if self.axis_override else compute_ik(self.pose)["u16"]
                        if any(abs(tgt[i] - self.output_axes_u16[i]) > 2.0 for i in range(6)):
                            should_stream = True
                    interval = 1.0 / max(5.0, min(60.0, float(self.stream_hz)))

                if trip_watchdog:
                    self.log_wire("ERR", "DEAD-MAN WATCHDOG (>2.5s no browser heartbeat) -> E-STOP + DISARM!")
                    try:
                        self.power_command("estop")
                    except Exception as exc:
                        self.log_wire("ERR", f"Watchdog E-STOP error: {exc}")
                elif should_stream and (now - last_stream) >= interval:
                    self._step_slew_and_send(now - last_stream, quiet=True)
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

    # -- FlyPT Mover UDP Relay Proxy (Hardened) --

    def start_proxy(self, listen_port: int, forward: bool, scale: float) -> dict[str, Any]:
        port = _finite_int(listen_port, 1024, 65535, "listen_port")
        sc_clean = _finite_float(scale, 0.1, 1.0, "scale")
        with self.lock:
            if forward:
                self.require_motion_armed("FlyPT Live Proxy Forward")
                if self.transport == "cdc":
                    raise ValueError("FlyPT UDP proxy live forwarding is only supported on UDP or SIM transport (not single-board CDC)")

        with self._proxy_lock:
            self._stop_proxy_unlocked()
            with self.lock:
                self.proxy_listen_port = port
                self.proxy_forward = bool(forward)
                self.proxy_scale = sc_clean
                self.proxy_packets = 0
                self._proxy_stop.clear()

            def _run() -> None:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind(("0.0.0.0", port))
                except OSError as exc:
                    self.log_wire("ERR", f"FlyPT proxy bind :{port} failed: {exc}")
                    with self.lock:
                        self.proxy_running = False
                    return
                sock.setblocking(False)
                with self.lock:
                    self.proxy_running = True
                self.log_wire("SYS", f"FlyPT UDP proxy listening on 0.0.0.0:{port}")
                last_pkt = time.monotonic()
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
                        # NO positive dt floor: packet floods get 0 slew step instead of bypassing limiter!
                        dt_p = max(0.0, min(0.2, now_p - last_pkt))
                        last_pkt = now_p
                        fwd_frame: str | None = None
                        park_req = False
                        with self.lock:
                            self.proxy_packets += 1
                            self.proxy_last_frame = text[:160]
                            fwd = self.proxy_forward and (self.transport == "sim" or self.armed)
                            lifted = self.power_state == "LIFTED"
                            sc = self.proxy_scale
                            parts = text.split()
                            if len(parts) >= 7 and parts[0] == "A":
                                try:
                                    raw_axes = [_finite_float(parts[i], 0.0, 65535.0, f"A{i}") for i in range(1, 7)]
                                    scaled = [
                                        max(0, min(65535, int(round(32767.0 + (v - 32767.0) * sc))))
                                        for v in raw_axes
                                    ]
                                    self.axis_override = True
                                    self.target_axes_u16 = scaled
                                    if fwd and lifted:
                                        max_step = self.max_slew_u16_per_sec * dt_p
                                        for i in range(6):
                                            diff = float(scaled[i]) - self.output_axes_u16[i]
                                            if abs(diff) <= max_step:
                                                self.output_axes_u16[i] = float(scaled[i])
                                            else:
                                                self.output_axes_u16[i] += math.copysign(max_step, diff)
                                        out_axes = [max(0, min(65535, int(round(v)))) for v in self.output_axes_u16]
                                        # Cap incoming tuning gains by GUI safe tuning limits!
                                        t = self.tuning
                                        rpm_in = _finite_int(parts[7], 0, 16383, "rpm") if len(parts) > 7 else 0
                                        acc_in = _finite_int(parts[8], 0, 100, "acc") if len(parts) > 8 else 0
                                        g_keys = ("vel_limit", "accel", "gain", "response", "rpm_gain", "travel")
                                        capped_g = []
                                        for idx, gk in enumerate(g_keys):
                                            in_g = _finite_int(parts[9 + idx], 0, 100, gk) if len(parts) > (9 + idx) else t[gk]
                                            capped_g.append(min(in_g, int(t[gk])))
                                        fwd_frame = (
                                            f"A {out_axes[0]} {out_axes[1]} {out_axes[2]} {out_axes[3]} {out_axes[4]} {out_axes[5]} "
                                            f"{rpm_in} {acc_in} {capped_g[0]} {capped_g[1]} {capped_g[2]} {capped_g[3]} {capped_g[4]} {capped_g[5]}"
                                        )
                                except (ValueError, OverflowError):
                                    pass
                            elif text in ("P2", "P 2") and fwd:
                                park_req = True
                            elif text in ("P3", "P 3"):
                                self.log_wire("SYS", "Blocked remote P3 Lift from FlyPT proxy (click P3 Lift in GUI instead)")
                        if park_req:
                            try:
                                self.power_command("park")
                            except Exception:
                                pass
                        elif fwd_frame is not None:
                            self.send_raw(fwd_frame, quiet=True)
                finally:
                    sock.close()
                    with self.lock:
                        self.proxy_running = False
                    self.log_wire("SYS", "FlyPT UDP proxy stopped")

            self._proxy_thread = threading.Thread(target=_run, daemon=True)
            self._proxy_thread.start()
            time.sleep(0.1)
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

        exp_sn = EXPECTED_BOARD_SERIALS[board]
        self.stop_spin_monitor()

        # If CDC was active, cleanly fall back to sim & disarm so we never leave an orphaned armed CDC state
        if self.transport == "cdc":
            self.configure_transport("sim")

        with self.lock:
            self.spin_board = board
            self.spin_axis = axis
            self.spin_data = {"status": "connecting"}
            self.spin_running = True

        # STRICTLY READ-ONLY: never writes requested_state=1 (prevents dropping a loaded axis into free-fall!)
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
            "    print(json.dumps(d), flush=True)\n"
            "    time.sleep(0.1)\n"
        )
        env = dict(os.environ)
        env["DYLD_LIBRARY_PATH"] = "/opt/homebrew/lib"
        with self._proc_lock:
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
                        d = json.loads(line)
                        with self.lock:
                            self.spin_data = d
                    except json.JSONDecodeError:
                        last_err = line[-240:]
            finally:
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

        with self.lock:
            if not self.detached_bench_mode:
                raise PermissionError(
                    "Blocked Calibration: Enable 'Detached Bench Mode' (Tab 1) first — calibration spins the motor shaft at 36A!"
                )
            if self.power_state in ("LIFTING", "LIFTED", "PAUSED"):
                raise PermissionError("Blocked Calibration: Park the rig first before calibrating over USB Fibre.")
            if self.cal_status["running"]:
                raise RuntimeError("Calibration already in progress")

        self.stop_spin_monitor()
        if self.transport == "cdc":
            self.configure_transport("sim")

        with self.lock:
            self.cal_status = {"running": True, "log": ["Starting bench calibration..."], "result": None}

        exp_sn = EXPECTED_BOARD_SERIALS[board]
        script = f"""
import json, time, odrive
print("Connecting to Board {board} ({exp_sn:#014x}) over USB Fibre v0.1...", flush=True)
odrv = odrive.find_any(serial_number="{exp_sn:012X}", timeout=30)
assert odrv.serial_number == {exp_sn}, f"Wrong board connected: {{hex(odrv.serial_number)}}"
ax = getattr(odrv, {axis!r})
print(f"Connected {{hex(odrv.serial_number)}} vbus={{odrv.vbus_voltage:.2f}}V", flush=True)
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
        print("Keeping startup_* = False (safe idle boot) until you inspect R/L/offset.", flush=True)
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
    }}), flush=True)
except Exception:
    try:
        ax.requested_state = 1
    except Exception:
        pass
    raise
"""

        def _cal_worker() -> None:
            env = dict(os.environ)
            env["DYLD_LIBRARY_PATH"] = "/opt/homebrew/lib"
            with self._proc_lock:
                proc = subprocess.Popen(
                    [str(LEGACY_PY), "-c", script],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    env=env,
                )
                self._cal_proc = proc
            assert proc.stdout is not None
            res_obj: dict[str, Any] = {"ok": False}
            for line in proc.stdout:
                line = line.rstrip()
                if line.startswith("RESULT:"):
                    try:
                        res_obj = json.loads(line[7:])
                    except json.JSONDecodeError:
                        pass
                else:
                    with self.lock:
                        self.cal_status["log"].append(line)
            rc = proc.wait()
            if rc != 0:
                res_obj = {"ok": False, "exit_code": rc}
            with self._proc_lock:
                if self._cal_proc is proc:
                    self._cal_proc = None
            with self.lock:
                self.cal_status["result"] = res_obj
                self.cal_status["running"] = False

        threading.Thread(target=_cal_worker, daemon=True).start()
        return {"ok": True, "started": True}

    def shutdown(self) -> None:
        self._stop_event.set()
        self.stop_proxy()
        self._kill_fibre_procs()
        with self.lock:
            need_park = self.power_state in ("LIFTING", "LIFTED", "PAUSED") and self.transport != "sim"
            cmd = "P 2" if self.transport == "cdc" else "P2"
        if need_park:
            for _ in range(3):
                self.send_raw(cmd, quiet=True)
                time.sleep(0.03)
        self._close_io_handles()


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

    def _check_host_and_origin(self, require_token: bool = False) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if ALLOWED_HOSTS and host not in ALLOWED_HOSTS:
            self._send_json({"ok": False, "error": f"Forbidden Host header: {host}"}, status=403)
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and ALLOWED_ORIGINS and origin not in ALLOWED_ORIGINS:
            self._send_json({"ok": False, "error": f"Forbidden cross-origin request: {origin}"}, status=403)
            return False
        if require_token:
            tok = (self.headers.get("X-Dragonfly-Token") or "").strip()
            if not secrets.compare_digest(tok, SESSION_TOKEN):
                self._send_json({"ok": False, "error": "Missing or invalid X-Dragonfly-Token (refresh page)"}, status=403)
                return False
            ctype = (self.headers.get("Content-Type") or "").lower()
            if not ctype.startswith("application/json"):
                self._send_json({"ok": False, "error": "Content-Type must be application/json"}, status=415)
                return False
        return True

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
        n = int(self.headers.get("Content-Length", "0"))
        if n < 0 or n > MAX_POST_BYTES:
            raise OverflowError(f"Request body exceeds {MAX_POST_BYTES} bytes")
        if n == 0:
            return {}
        data = json.loads(self.rfile.read(n).decode("utf-8"), parse_constant=_reject_nonfinite)
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:
        if not self._check_host_and_origin(require_token=False):
            return
        path = urlparse(self.path).path

        if path == "/api/state":
            self._send_json(RIG.get_snapshot())
            return

        if path == "/api/discover":
            self._send_json(discover_hardware())
            return

        if path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q: queue.Queue = queue.Queue(maxsize=4)
            with RIG.lock:
                RIG.subscribers.append(q)
                RIG._last_heartbeat = time.monotonic()
            try:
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

        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (GUI_DIR / rel).resolve()
        if not target.is_relative_to(GUI_DIR.resolve()) or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        mime = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".json": "application/json",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".jpg": "image/jpeg",
        }.get(target.suffix.lower(), "application/octet-stream")
        data = target.read_bytes()
        if rel == "index.html":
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
        if not self._check_host_and_origin(require_token=True):
            return
        path = urlparse(self.path).path
        try:
            body = self._read_json()

            if path == "/api/heartbeat":
                with RIG.lock:
                    RIG._last_heartbeat = time.monotonic()
                self._send_json({"ok": True})
                return

            if path == "/api/transport":
                res = RIG.configure_transport(
                    mode=str(body.get("mode", "sim")),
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
                action = str(body.get("action", "park"))
                try:
                    res = RIG.power_command(action)
                    self._send_json(res)
                except RuntimeError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
                return

            if path == "/api/pose":
                with RIG.lock:
                    if RIG.transport != "sim" and not RIG.armed and RIG.power_state in ("LIFTING", "LIFTED"):
                        raise PermissionError("Hardware is DISARMED while lifted — park or arm before changing pose.")
                    if "streaming" in body:
                        want_stream = bool(body["streaming"])
                        if want_stream:
                            RIG.require_motion_armed("Continuous Streaming")
                            if RIG.power_state != "LIFTED":
                                raise ValueError("Rig must be LIFTED (P3 complete) before enabling streaming.")
                        RIG.streaming = want_stream
                    if "stream_hz" in body:
                        RIG.stream_hz = _finite_float(body["stream_hz"], 5.0, 60.0, "stream_hz")
                    pose_touched = False
                    for k, (lo, hi) in POSE_LIMITS.items():
                        if k in body:
                            RIG.pose[k] = _finite_float(body[k], lo, hi, k)
                            pose_touched = True
                    if pose_touched:
                        RIG.axis_override = False
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/axes":
                RIG.require_bench_mode_if_hw("Direct Individual Axis Override")
                vals = body.get("axes_u16")
                if not isinstance(vals, list) or len(vals) != 6:
                    raise ValueError("axes_u16 must be a list of exactly 6 integers (0..65535)")
                clean_vals = [_finite_int(v, 0, 65535, f"axis[{i}]") for i, v in enumerate(vals)]
                with RIG.lock:
                    RIG.axis_override = True
                    RIG.target_axes_u16 = clean_vals
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/tuning":
                with RIG.lock:
                    for k in ("vel_limit", "accel", "gain", "response", "rpm_gain", "travel"):
                        if k in body:
                            lo = 0 if k == "rpm_gain" else 10
                            RIG.tuning[k] = _finite_int(body[k], lo, 100, k)
                RIG.push_tuning()
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/tactile":
                with RIG.lock:
                    if "rpm" in body:
                        RIG.tactile["rpm"] = _finite_int(body["rpm"], 0, 18000, "rpm")
                    if "throttle" in body:
                        RIG.tactile["throttle"] = _finite_float(body["throttle"], 0.0, 1.0, "throttle")
                    if "bumps" in body:
                        bumps = body["bumps"]
                        if not isinstance(bumps, list) or len(bumps) != 4:
                            raise ValueError("bumps must be a list of exactly 4 numbers")
                        RIG.tactile["bumps"] = [_finite_float(x, -10.0, 10.0, f"bump[{i}]") for i, x in enumerate(bumps)]
                RIG.push_tactile()
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/test_move":
                RIG.require_bench_mode_if_hw("Single-Motor x Move")
                if RIG.transport == "udp":
                    raise PermissionError("Blocked 'x' over UDP: broadcast 'x' would move 3 boards simultaneously! Switch to single-board USB CDC.")
                motor = _finite_int(body.get("motor", 0), 0, 1, "motor")
                pos = _finite_float(body.get("pos", 0.0), 0.0, 40000.0, "pos")
                speed = _finite_float(body.get("speed", 1000.0), 100.0, 5000.0, "speed")
                ok, replies = RIG.send_raw(f"x {motor} {pos:.1f} {speed:.1f}", expect_reply=True)
                RIG.broadcast_state()
                if not ok:
                    raise RuntimeError("x move TX failed")
                self._send_json({"ok": True, "replies": replies})
                return

            if path == "/api/wave":
                mode = str(body.get("mode", "off"))
                allowed_waves = {"off", "heave_sine", "roll_rock", "pitch_nod", "circle_orbit", "axis_sweep"}
                if mode not in allowed_waves:
                    raise ValueError(f"Unknown wave mode: {mode}")
                if mode != "off":
                    RIG.require_motion_armed(f"Wave '{mode}'")
                    if RIG.power_state != "LIFTED":
                        raise ValueError("Rig must be LIFTED (P3 complete) before starting a wave.")
                    if mode == "axis_sweep":
                        RIG.require_bench_mode_if_hw("Axis 1-6 Sweep")
                amp = _finite_float(body["amplitude"], 0.05, 1.0, "amplitude") if "amplitude" in body else None
                freq = _finite_float(body["freq_hz"], 0.05, 1.0, "freq_hz") if "freq_hz" in body else None
                with RIG.lock:
                    prev_mode = RIG.wave["mode"]
                    RIG.wave["mode"] = mode
                    if amp is not None:
                        RIG.wave["amplitude"] = amp
                    if freq is not None:
                        RIG.wave["freq_hz"] = freq
                    # Only reset envelope/phase when starting a new wave from off (prevents mid-wave snaps!)
                    if prev_mode != mode:
                        RIG.wave["t0"] = time.monotonic()
                        RIG.wave["phase"] = 0.0
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/query":
                cmd = _validate_ascii_line(str(body.get("cmd", "c8")))
                if cmd not in READONLY_QUERY_ALLOWLIST:
                    RIG.require_bench_mode_if_hw(f"Raw mutating command '{cmd}'")
                    if cmd.upper().startswith(("P3", "P 3")):
                        raise PermissionError("Use the P3 Lift button instead of raw console so power state & lockout stay synced.")
                ok, replies = RIG.send_raw(cmd, expect_reply=True)
                RIG.broadcast_state()
                if not ok:
                    raise RuntimeError(f"Command TX failed: {cmd}")
                self._send_json({"ok": True, "replies": replies})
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
    ap = argparse.ArgumentParser(description="Dragonfly Mission Control web server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--allow-remote-unsafe", action="store_true",
                    help="Allow binding outside localhost (NOT recommended for live rig control)")
    args = ap.parse_args()

    if args.host not in ("127.0.0.1", "localhost", "::1") and not args.allow_remote_unsafe:
        print("Refusing to bind outside localhost without --allow-remote-unsafe!")
        return 2

    ALLOWED_HOSTS.update({
        f"127.0.0.1:{args.port}",
        f"localhost:{args.port}",
        f"[::1]:{args.port}",
        f"{args.host}:{args.port}",
    })
    ALLOWED_ORIGINS.update({
        f"http://127.0.0.1:{args.port}",
        f"http://localhost:{args.port}",
        f"http://[::1]:{args.port}",
        f"http://{args.host}:{args.port}",
    })

    server = QuietThreadingHTTPServer((args.host, args.port), Handler)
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
