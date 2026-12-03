#!/usr/bin/env python3
"""
Dragonfly Mission Control — Safety-Hardened Local Web GUI Backend for the Insecta Tech Dragonfly 6-DOF Rig.

Safety interlocks enforced in the backend (independent of browser UI):
  1. Hardware starts DISARMED whenever switching to UDP or USB CDC (read-only queries + Park/E-Stop only).
  2. Mandatory slew-rate limiter smooths all outgoing actuator targets (prevents instantaneous step jumps).
  3. Individual axis override (/api/axes), axis_sweep, and single-motor 'x' moves are BLOCKED on real
     hardware unless detached_bench_mode is explicitly enabled (prevents racking an assembled hexapod).
  4. E-STOP immediately disarms hardware, kills waves & proxy forwarding, and transmits 5x redundant stop frames.
  5. Dead-man watchdog halts waves/streaming if all browser SSE clients disconnect for >2.0 s.
  6. Exact Base.png / Platform.png clockwise Stewart platform inverse kinematics (+Y = Forward / Power Socket).
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import queue
import re
import select
import signal
import socket
import subprocess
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


# ---------------------------------------------------------------------------
# Exact 6-DOF Stewart Platform Inverse Kinematics (Base.png + Platform.png)
# Coordinate frame: +X = Right, +Y = Forward (Dash / Power Socket), +Z = Up
# L1=1030 (long), L2=125 (short), L3=125 (short), L4=1030 (long), Middle=1025, Range=200
# ---------------------------------------------------------------------------

def _ring_geometry(long_span: float, short_span: float) -> tuple[float, float]:
    """Return (circumradius_mm, half_pair_angle_rad) for a symmetric 3-arm hexapod ring."""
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
HALF_STROKE_MM = 200.0


def _nominal_z() -> float:
    dx = PLAT_PTS[0][0] - BASE_PTS[0][0]
    dy = PLAT_PTS[0][1] - BASE_PTS[0][1]
    return math.sqrt(max(100.0, NOMINAL_LENGTH * NOMINAL_LENGTH - (dx * dx + dy * dy)))


NOMINAL_Z = _nominal_z()

# Conservative hard pose clamps (protects U-joints / pushrods)
POSE_LIMITS = {
    "surge": (-100.0, 100.0),
    "sway": (-100.0, 100.0),
    "heave": (-120.0, 120.0),
    "roll": (-14.0, 14.0),
    "pitch": (-14.0, 14.0),
    "yaw": (-16.0, 16.0),
}


def compute_ik(pose: dict[str, float]) -> dict[str, Any]:
    """
    Compute 6 actuator lengths (mm) and 16-bit targets (0..65535) for Base.png / Platform.png:
      +sway = +X (Right), +surge = +Y (Forward), +heave = +Z (Up)
      +pitch = nose (+Y) UP (rotation about +X)
      +roll  = right (+X) DOWN / left (+X<0) UP (rotation about +Y)
      +yaw   = CCW looking from above (rotation about +Z)
    """
    tx = max(POSE_LIMITS["sway"][0], min(POSE_LIMITS["sway"][1], float(pose.get("sway", 0.0))))
    ty = max(POSE_LIMITS["surge"][0], min(POSE_LIMITS["surge"][1], float(pose.get("surge", 0.0))))
    tz = max(POSE_LIMITS["heave"][0], min(POSE_LIMITS["heave"][1], float(pose.get("heave", 0.0))))

    # +pitch lifts +Y (nose up) -> +rx about +X maps (0, +y, 0) -> (0, y*cos, +y*sin)
    rx = math.radians(max(POSE_LIMITS["pitch"][0], min(POSE_LIMITS["pitch"][1], float(pose.get("pitch", 0.0)))))
    # +roll drops +X (right down) -> +ry about +Y maps (+x, 0, 0) -> (x*cos, 0, -x*sin)
    ry = math.radians(max(POSE_LIMITS["roll"][0], min(POSE_LIMITS["roll"][1], float(pose.get("roll", 0.0)))))
    rz = math.radians(max(POSE_LIMITS["yaw"][0], min(POSE_LIMITS["yaw"][1], float(pose.get("yaw", 0.0)))))

    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)

    # R = Rz * Ry * Rx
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
    u16_targets: list[int] = []
    plat_world: list[list[float]] = []
    clamped = False

    for i in range(6):
        px, py, pz = PLAT_PTS[i]
        wx = r00 * px + r01 * py + r02 * pz + tx
        wy = r10 * px + r11 * py + r12 * pz + ty
        wz = r20 * px + r21 * py + r22 * pz + NOMINAL_Z + tz
        plat_world.append([round(wx, 2), round(wy, 2), round(wz, 2)])

        bx, by, bz = BASE_PTS[i]
        length = math.sqrt((wx - bx) ** 2 + (wy - by) ** 2 + (wz - bz) ** 2)
        delta = length - NOMINAL_LENGTH
        norm = (delta + HALF_STROKE_MM) / (2.0 * HALF_STROKE_MM)
        if norm < 0.0 or norm > 1.0:
            clamped = True
        norm_c = max(0.0, min(1.0, norm))
        lengths_mm.append(round(length, 2))
        u16_targets.append(int(round(norm_c * 65535.0)))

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
            sn = int(float(parts[3]))
            return {"type": "serial", "serial_dec": sn, "serial_hex": f"0x{sn:016x}"}
        except ValueError:
            return None
    if tag == "T1001" and len(parts) >= 17:
        try:
            vals = parts[3:17]
            did_idx = int(vals[12])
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
                "drive_id": DRIVE_ID_DECODE.get(did_idx, did_idx),
                "stroke_mm": int(vals[13]),
            }
        except (ValueError, IndexError):
            return None
    if tag == "T1000" and len(parts) >= 10:
        return {"type": "status", "fields": parts[3:]}
    if tag == "T1010" and len(parts) >= 6:
        return {"type": "move_echo", "axis": parts[3], "pos": parts[4], "vel": parts[5]}
    return {"type": "raw", "line": line}


# ---------------------------------------------------------------------------
# Hardware Controller With Safety Interlocks & Slew-Rate Limiter
# ---------------------------------------------------------------------------

class RigController:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.transport = "sim"  # sim | udp | cdc
        self.armed = False  # Hardware motion output interlock (ALWAYS False on hardware select & after E-STOP)
        self.detached_bench_mode = False  # Required to allow single-axis override / axis_sweep / 'x' on real HW
        self.max_slew_u16_per_sec = 10000.0  # ~78 mm/s max slew ramp — prevents sudden step jumps!

        self.udp_target_ip = "255.255.255.255"
        self.udp_port = 20108
        self.udp_bind_ip = "0.0.0.0"
        self.cdc_port = ""
        self.cdc_fd: int | None = None
        self.udp_sock: socket.socket | None = None

        self.power_state = "PARKED"  # PARKED | LIFTED | PAUSED | ESTOPPED
        self.pose = {"surge": 0.0, "sway": 0.0, "heave": 0.0, "roll": 0.0, "pitch": 0.0, "yaw": 0.0}
        self.axis_override = False
        self.target_axes_u16 = [32767] * 6
        self.output_axes_u16 = [32767.0] * 6  # Slew-limited actual transmitted targets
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

        self.wave = {"mode": "off", "amplitude": 0.30, "freq_hz": 0.30, "t0": 0.0}

        # Wire log ring buffer
        self.wire_log: list[dict[str, Any]] = []
        self.last_parsed: dict[str, Any] = {}

        # FlyPT Mover UDP proxy
        self.proxy_running = False
        self.proxy_listen_port = 20109
        self.proxy_forward = False
        self.proxy_scale = 0.5
        self.proxy_packets = 0
        self.proxy_last_frame = ""
        self._proxy_thread: threading.Thread | None = None
        self._proxy_stop = threading.Event()

        # Fibre v0.1 Hand-Spin Encoder Monitor
        self.spin_running = False
        self.spin_board = "56"
        self.spin_axis = "axis1"
        self.spin_data: dict[str, Any] = {}
        self._spin_proc: subprocess.Popen | None = None
        self._spin_thread: threading.Thread | None = None

        # Calibration job state
        self.cal_status: dict[str, Any] = {"running": False, "log": [], "result": None}

        # SSE subscribers & dead-man watchdog
        self.subscribers: list[queue.Queue] = []
        self._last_client_seen = time.monotonic()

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
                    f"Blocked '{action_name}': Single-axis motion can rack/bend an assembled hexapod. "
                    "Enable 'Detached Bench Mode' only when testing a mechanically disconnected actuator."
                )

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
                "pose": dict(self.pose),
                "axis_override": self.axis_override,
                "target_axes_u16": tgt,
                "axes_u16": out_int if self.power_state == "LIFTED" else tgt,
                "ik": ik,
                "tuning": dict(self.tuning),
                "tactile": {
                    "rpm": self.tactile["rpm"],
                    "throttle": self.tactile["throttle"],
                    "bumps": list(self.tactile["bumps"]),
                },
                "stream_hz": self.stream_hz,
                "streaming": self.streaming,
                "wave": dict(self.wave),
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

    def close_cdc(self) -> None:
        if self.cdc_fd is not None:
            try:
                os.close(self.cdc_fd)
            except OSError:
                pass
            self.cdc_fd = None

    def close_udp(self) -> None:
        if self.udp_sock is not None:
            try:
                self.udp_sock.close()
            except OSError:
                pass
            self.udp_sock = None

    def configure_transport(self, mode: str, udp_ip: str | None = None, udp_port: int | None = None,
                            udp_bind_ip: str | None = None, cdc_port: str | None = None) -> dict[str, Any]:
        with self.lock:
            self.close_cdc()
            self.close_udp()
            # ALWAYS disarm & stop motion whenever switching transports!
            self.armed = False
            self.detached_bench_mode = False
            self.wave["mode"] = "off"
            self.streaming = False
            self.proxy_forward = False
            self.power_state = "PARKED"
            self.output_axes_u16 = [32767.0] * 6
            self.transport = mode
            if udp_ip:
                self.udp_target_ip = udp_ip
            if udp_port:
                self.udp_port = int(udp_port)
            if udp_bind_ip is not None:
                self.udp_bind_ip = udp_bind_ip or "0.0.0.0"
            if cdc_port is not None:
                self.cdc_port = cdc_port

            if mode == "udp":
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((self.udp_bind_ip, 0))
                sock.setblocking(False)
                self.udp_sock = sock
                self.log_wire("SYS", f"UDP ready (DISARMED) -> {self.udp_target_ip}:{self.udp_port} (bind {self.udp_bind_ip})")
            elif mode == "cdc":
                if not self.cdc_port:
                    ports = sorted(glob.glob("/dev/cu.usbmodem*"))
                    if not ports:
                        self.transport = "sim"
                        raise RuntimeError("No /dev/cu.usbmodem* device found")
                    self.cdc_port = ports[0]
                fd = os.open(self.cdc_port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
                attrs = termios.tcgetattr(fd)
                attrs[0] = attrs[1] = attrs[3] = 0
                attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
                self.cdc_fd = fd
                self.log_wire("SYS", f"USB CDC open (DISARMED, read-only until armed) -> {self.cdc_port}")
            else:
                self.log_wire("SYS", "Simulation / Dry-Run mode active (no hardware output)")
        self.broadcast_state()
        return {"ok": True, "transport": self.transport, "armed": self.armed, "cdc_port": self.cdc_port}

    def set_safety(self, armed: bool | None = None, detached_bench_mode: bool | None = None,
                   max_slew: float | None = None) -> dict[str, Any]:
        with self.lock:
            if armed is not None:
                self.armed = bool(armed)
                if not self.armed:
                    self.wave["mode"] = "off"
                    self.streaming = False
                    self.proxy_forward = False
                    self.detached_bench_mode = False
                self.log_wire("SYS", f"Hardware output {'ARMED' if self.armed else 'DISARMED'}")
            if detached_bench_mode is not None:
                self.detached_bench_mode = bool(detached_bench_mode)
                self.log_wire("SYS", f"Detached Bench Mode: {'ON' if self.detached_bench_mode else 'OFF'}")
            if max_slew is not None:
                self.max_slew_u16_per_sec = max(2000.0, min(25000.0, float(max_slew)))
        self.broadcast_state()
        return {"ok": True, "armed": self.armed, "detached_bench_mode": self.detached_bench_mode}

    def send_raw(self, line: str, expect_reply: bool = False, quiet: bool = False) -> list[str]:
        """Send one CR-terminated ASCII command over active transport."""
        clean = line.strip()
        payload = (clean + "\r").encode("ascii")
        replies: list[str] = []

        with self.lock:
            if not quiet:
                self.log_wire("TX", f"[{self.transport}] {clean}")

            if self.transport == "sim":
                if clean == "c8":
                    sim_reply = "D1 T999 0 35700666019926"
                    self.log_wire("RX", sim_reply, parse_insecta_reply(sim_reply))
                    replies.append(sim_reply)
                elif clean.startswith("C 8 "):
                    sim_reply = "D1 T1001 0 4 4096 1 1 25 15 70 1.25 30 150 1 1 2 600"
                    self.log_wire("RX", sim_reply, parse_insecta_reply(sim_reply))
                    replies.append(sim_reply)
                return replies

            if self.transport == "udp" and self.udp_sock is not None:
                try:
                    self.udp_sock.sendto(payload, (self.udp_target_ip, self.udp_port))
                except OSError as exc:
                    self.log_wire("ERR", f"UDP send failed: {exc}")
                if expect_reply:
                    deadline = time.monotonic() + 0.35
                    while time.monotonic() < deadline:
                        r, _, _ = select.select([self.udp_sock], [], [], 0.05)
                        if not r:
                            continue
                        try:
                            data, addr = self.udp_sock.recvfrom(2048)
                            for ln in data.decode("ascii", "ignore").splitlines():
                                ln = ln.strip()
                                if ln:
                                    self.log_wire("RX", f"({addr[0]}) {ln}", parse_insecta_reply(ln))
                                    replies.append(ln)
                        except OSError:
                            break
                return replies

            if self.transport == "cdc" and self.cdc_fd is not None:
                try:
                    os.write(self.cdc_fd, payload)
                except OSError as exc:
                    self.log_wire("ERR", f"CDC write failed: {exc}")
                    return replies
                if expect_reply:
                    time.sleep(0.18)
                    buf = b""
                    deadline = time.monotonic() + 0.35
                    while time.monotonic() < deadline:
                        r, _, _ = select.select([self.cdc_fd], [], [], 0.05)
                        if not r:
                            if buf:
                                break
                            continue
                        try:
                            chunk = os.read(self.cdc_fd, 4096)
                            if not chunk:
                                break
                            buf += chunk
                        except OSError:
                            break
                    for ln in buf.decode("ascii", "ignore").splitlines():
                        ln = ln.strip()
                        if ln:
                            self.log_wire("RX", ln, parse_insecta_reply(ln))
                            replies.append(ln)
                return replies
        return replies

    # -- High-level Insecta Commands --

    def power_command(self, action: str) -> dict[str, Any]:
        with self.lock:
            if action == "estop":
                # ALWAYS permitted — disarms hardware, kills all motion, blasts 5x stop frames!
                self.armed = False
                self.detached_bench_mode = False
                self.wave["mode"] = "off"
                self.streaming = False
                self.proxy_forward = False
                self.power_state = "ESTOPPED"
                cmd = "P 1" if self.transport == "cdc" else "P2"
                for i in range(5):
                    self.send_raw(cmd, quiet=(i > 0))
                    if self.transport != "sim":
                        time.sleep(0.03)
                self.log_wire("SYS", "E-STOP EXECUTED (5x stop sent, hardware DISARMED)")
            elif action == "park":
                # ALWAYS permitted even when disarmed (safe direction)
                self.wave["mode"] = "off"
                self.streaming = False
                self.power_state = "PARKED"
                cmd = "P 2" if self.transport == "cdc" else "P2"
                for i in range(3):
                    self.send_raw(cmd, quiet=(i > 0))
                    if self.transport != "sim":
                        time.sleep(0.03)
            elif action == "pause":
                # ALWAYS permitted even when disarmed (safe direction)
                self.wave["mode"] = "off"
                self.streaming = False
                self.power_state = "PAUSED"
                self.send_raw("P 1")
            elif action == "lift":
                self.require_motion_armed("P3 Lift")
                self.pose = {"surge": 0.0, "sway": 0.0, "heave": 0.0, "roll": 0.0, "pitch": 0.0, "yaw": 0.0}
                self.axis_override = False
                self.target_axes_u16 = [32767] * 6
                self.output_axes_u16 = [32767.0] * 6
                self.power_state = "LIFTED"
                cmd = "P 3" if self.transport == "cdc" else "P3"
                self.send_raw(cmd)
            elif action == "resume":
                self.require_motion_armed("P0 Resume")
                self.power_state = "LIFTED"
                self.send_raw("P 0")
            else:
                raise ValueError(f"Unknown power action: {action}")
        self.broadcast_state()
        return {"ok": True, "power_state": self.power_state, "armed": self.armed}

    def _step_slew_and_send(self, dt: float, quiet: bool = True) -> None:
        with self.lock:
            if self.power_state != "LIFTED":
                return
            if self.transport != "sim" and not self.armed:
                return
            target = list(self.target_axes_u16) if self.axis_override else compute_ik(self.pose)["u16"]
            max_step = self.max_slew_u16_per_sec * max(0.005, min(0.2, dt))
            for i in range(6):
                diff = float(target[i]) - self.output_axes_u16[i]
                if abs(diff) <= max_step:
                    self.output_axes_u16[i] = float(target[i])
                else:
                    self.output_axes_u16[i] += math.copysign(max_step, diff)
            axes = [max(0, min(65535, int(round(v)))) for v in self.output_axes_u16]
            t = self.tuning
            tac = self.tactile
            if self.transport in ("udp", "sim"):
                rpm14 = max(0, min(16383, int(tac["rpm"])))
                acc100 = max(0, min(100, int(round(tac["throttle"] * 100.0))))
                frame = (
                    f"A {axes[0]} {axes[1]} {axes[2]} {axes[3]} {axes[4]} {axes[5]} "
                    f"{rpm14} {acc100} {int(t['vel_limit'])} {int(t['accel'])} "
                    f"{int(t['gain'])} {int(t['response'])} {int(t['rpm_gain'])} {int(t['travel'])}"
                )
                self.send_raw(frame, expect_reply=False, quiet=quiet)
            elif self.transport == "cdc":
                for idx, val in enumerate(axes, start=1):
                    self.send_raw(f"A {idx} {val}", expect_reply=False, quiet=quiet)

    def push_tuning(self) -> None:
        with self.lock:
            if self.transport != "sim" and not self.armed:
                return
            t = self.tuning
            if self.transport == "cdc":
                cmd = f"G 0 {t['vel_limit']} {t['accel']} {t['gain']} {t['response']} {t['rpm_gain']} {t['travel']}"
                self.send_raw(cmd)

    def push_tactile(self) -> None:
        with self.lock:
            if self.transport != "sim" and not self.armed:
                return
            tac = self.tactile
            if self.transport == "cdc":
                self.send_raw(f"T 48 {tac['rpm']} 0 0 0")
                self.send_raw(f"E2 {tac['throttle']:.3f}")
                b = tac["bumps"]
                self.send_raw(f"T 100 {b[0]:.3f} {b[1]:.3f} {b[2]:.3f} {b[3]:.3f}")

    # -- Background Loop (Dead-Man Watchdog + Wave Envelope + Slew-Limited Streaming) --

    def _loop(self) -> None:
        last_sse = 0.0
        last_stream = time.monotonic()
        while not self._stop_event.is_set():
            now = time.monotonic()
            should_stream = False
            with self.lock:
                # Dead-man watchdog: if browser disconnects while active on real hardware, freeze!
                if self.subscribers:
                    self._last_client_seen = now
                elif (self.transport != "sim" and self.armed and
                      (self.wave["mode"] != "off" or self.streaming) and
                      (now - self._last_client_seen) > 2.0):
                    self.wave["mode"] = "off"
                    self.streaming = False
                    self.power_state = "PAUSED"
                    self.send_raw("P 1")
                    self.log_wire("ERR", "DEAD-MAN WATCHDOG: No browser client for 2s -> sent P 1 Freeze")

                mode = self.wave["mode"]
                if mode != "off" and self.power_state == "LIFTED":
                    dt_wave = now - self.wave["t0"]
                    # Smooth 1.5s soft-start envelope prevents initial step jumps (especially cos(0)!)
                    env = min(1.0, max(0.0, dt_wave / 1.5))
                    amp = max(0.0, min(1.0, float(self.wave["amplitude"]))) * env
                    w = 2.0 * math.pi * max(0.05, min(1.2, float(self.wave["freq_hz"])))
                    s = math.sin(w * dt_wave)
                    c = math.cos(w * dt_wave)
                    self.axis_override = False
                    if mode == "heave_sine":
                        self.pose = {"surge": 0, "sway": 0, "heave": s * 70.0 * amp, "roll": 0, "pitch": 0, "yaw": 0}
                    elif mode == "roll_rock":
                        self.pose = {"surge": 0, "sway": 0, "heave": 0, "roll": s * 8.0 * amp, "pitch": 0, "yaw": 0}
                    elif mode == "pitch_nod":
                        self.pose = {"surge": 0, "sway": 0, "heave": 0, "roll": 0, "pitch": s * 8.0 * amp, "yaw": 0}
                    elif mode == "circle_orbit":
                        self.pose = {"surge": c * 50.0 * amp, "sway": s * 50.0 * amp, "heave": 0, "roll": s * 5.0 * amp, "pitch": c * 5.0 * amp, "yaw": 0}
                    elif mode == "axis_sweep":
                        if self.transport == "sim" or self.detached_bench_mode:
                            self.axis_override = True
                            active = int(dt_wave * 0.5) % 6
                            self.target_axes_u16 = [32767] * 6
                            self.target_axes_u16[active] = int(32767 + s * 10000 * amp)
                        else:
                            self.wave["mode"] = "off"
                    should_stream = True
                elif self.streaming and self.power_state == "LIFTED":
                    should_stream = True
                elif self.power_state == "LIFTED" and (self.transport == "sim" or self.armed):
                    # Keep slewing smoothly toward target whenever slider moved until caught up
                    tgt = list(self.target_axes_u16) if self.axis_override else compute_ik(self.pose)["u16"]
                    if any(abs(tgt[i] - self.output_axes_u16[i]) > 2.0 for i in range(6)):
                        should_stream = True
                interval = 1.0 / max(5.0, min(60.0, float(self.stream_hz)))

            if should_stream and (now - last_stream) >= interval:
                self._step_slew_and_send(now - last_stream, quiet=True)
                last_stream = now

            if (now - last_sse) >= 0.08:
                self.broadcast_state()
                last_sse = now

            time.sleep(0.01)

    # -- FlyPT Mover UDP Relay Proxy --

    def start_proxy(self, listen_port: int, forward: bool, scale: float) -> dict[str, Any]:
        if forward:
            self.require_motion_armed("FlyPT Live Proxy Forward")
        self.stop_proxy()
        with self.lock:
            self.proxy_listen_port = int(listen_port)
            self.proxy_forward = bool(forward)
            self.proxy_scale = max(0.1, min(1.0, float(scale)))
            self.proxy_packets = 0
            self._proxy_stop.clear()

        def _run() -> None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("0.0.0.0", self.proxy_listen_port))
            except OSError as exc:
                self.log_wire("ERR", f"FlyPT proxy bind :{self.proxy_listen_port} failed: {exc}")
                with self.lock:
                    self.proxy_running = False
                return
            sock.setblocking(False)
            with self.lock:
                self.proxy_running = True
            self.log_wire("SYS", f"FlyPT UDP proxy listening on 0.0.0.0:{self.proxy_listen_port}")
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
                    dt_p = max(0.005, min(0.2, now_p - last_pkt))
                    last_pkt = now_p
                    with self.lock:
                        self.proxy_packets += 1
                        self.proxy_last_frame = text
                        fwd = self.proxy_forward and (self.transport == "sim" or self.armed)
                        sc = self.proxy_scale
                        estopped = self.power_state == "ESTOPPED"
                        parts = text.split()
                        if len(parts) >= 7 and parts[0] == "A":
                            try:
                                raw_axes = [int(float(parts[i])) for i in range(1, 7)]
                                scaled = [
                                    max(0, min(65535, int(32767 + (v - 32767) * sc)))
                                    for v in raw_axes
                                ]
                                self.axis_override = True
                                self.target_axes_u16 = scaled
                                if fwd and not estopped:
                                    # Slew-limit forwarded FlyPT frames too (prevents violent jump on game alt-tab!)
                                    max_step = self.max_slew_u16_per_sec * dt_p
                                    for i in range(6):
                                        diff = float(scaled[i]) - self.output_axes_u16[i]
                                        if abs(diff) <= max_step:
                                            self.output_axes_u16[i] = float(scaled[i])
                                        else:
                                            self.output_axes_u16[i] += math.copysign(max_step, diff)
                                    parts[1:7] = [str(max(0, min(65535, int(round(v))))) for v in self.output_axes_u16]
                                    self.send_raw(" ".join(parts), quiet=True)
                            except ValueError:
                                pass
                        elif text in ("P3", "P2", "P 3", "P 2", "P 1", "P 0") and fwd and not estopped:
                            if text in ("P3", "P 3"):
                                self.power_state = "LIFTED"
                                self.output_axes_u16 = [32767.0] * 6
                            elif text in ("P2", "P 2"):
                                self.power_state = "PARKED"
                            elif text in ("P 1",):
                                self.power_state = "PAUSED"
                            self.send_raw(text)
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

    def stop_proxy(self) -> None:
        self._proxy_stop.set()
        if self._proxy_thread and self._proxy_thread.is_alive():
            self._proxy_thread.join(timeout=1.0)
        with self.lock:
            self.proxy_running = False

    # -- Fibre v0.1 Hand-Spin Encoder Monitor & Axis 6 Bench Calibration --

    def start_spin_monitor(self, board: str = "56", axis: str = "axis1") -> dict[str, Any]:
        self.stop_spin_monitor()
        if not LEGACY_PY.exists():
            raise RuntimeError(f"Legacy ODrive 0.4.12 venv not found at {LEGACY_PY}")
        with self.lock:
            self.close_cdc()
            self.spin_board = board
            self.spin_axis = axis
            self.spin_data = {"status": "connecting"}
            self.spin_running = True

        script = (
            "import json, sys, time, odrive\n"
            "odrv = odrive.find_any(timeout=25)\n"
            f"ax = getattr(odrv, {axis!r})\n"
            "ax.requested_state = 1\n"
            "cpr = float(ax.encoder.config.cpr)\n"
            "start_cnt = ax.encoder.shadow_count\n"
            "while True:\n"
            "    cnt = ax.encoder.shadow_count\n"
            "    d = {'status':'live','serial':hex(odrv.serial_number),'vbus':round(odrv.vbus_voltage,2),"
            "         'state':ax.current_state,'err':hex(ax.error),'enc_err':hex(ax.encoder.error),"
            "         'shadow_count':cnt,'delta_counts':cnt-start_cnt,'revs':round((cnt-start_cnt)/cpr,3),"
            "         'pos_estimate':round(ax.encoder.pos_estimate,1),'vel_estimate':round(ax.encoder.vel_estimate,1),"
            "         'index_found':bool(ax.encoder.index_found),'is_ready':bool(ax.encoder.is_ready),'cpr':int(cpr)}\n"
            "    print(json.dumps(d), flush=True)\n"
            "    time.sleep(0.1)\n"
        )
        env = dict(os.environ)
        env["DYLD_LIBRARY_PATH"] = "/opt/homebrew/lib"
        proc = subprocess.Popen(
            [str(LEGACY_PY), "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        self._spin_proc = proc

        def _reader() -> None:
            assert proc.stdout is not None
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
                        pass
            finally:
                err_txt = proc.stderr.read().strip() if proc.stderr else ""
                with self.lock:
                    if err_txt and self.spin_running:
                        self.spin_data = {"status": "error", "error": err_txt[-400:]}
                    self.spin_running = False

        self._spin_thread = threading.Thread(target=_reader, daemon=True)
        self._spin_thread.start()
        return {"ok": True, "running": True}

    def stop_spin_monitor(self) -> None:
        with self.lock:
            self.spin_running = False
        if self._spin_proc and self._spin_proc.poll() is None:
            self._spin_proc.terminate()
            try:
                self._spin_proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._spin_proc.kill()
        self._spin_proc = None

    def run_axis_calibration(self, board: str, axis: str, enable_startup: bool, confirmed_safe: bool) -> dict[str, Any]:
        if not confirmed_safe:
            raise ValueError("Safety confirmation required (actuator must be detached, horizontal, extended >= 10 cm)")
        if not LEGACY_PY.exists():
            raise RuntimeError(f"Legacy ODrive 0.4.12 venv not found at {LEGACY_PY}")
        self.stop_spin_monitor()
        with self.lock:
            if self.cal_status["running"]:
                raise RuntimeError("Calibration already in progress")
            self.close_cdc()
            self.cal_status = {"running": True, "log": ["Starting bench calibration..."], "result": None}

        expected_map = {"12": 0x0000205135853056, "34": 0x0000207C35853056, "56": 0x0000207835843056}
        exp_sn = expected_map[board]

        script = f"""
import json, time, odrive
print("Connecting to Board {board} over USB Fibre v0.1...", flush=True)
odrv = odrive.find_any(timeout=30)
assert odrv.serial_number == {exp_sn}, f"Wrong board connected: {{hex(odrv.serial_number)}}"
ax = getattr(odrv, {axis!r})
print(f"Connected {{hex(odrv.serial_number)}} vbus={{odrv.vbus_voltage:.2f}}V", flush=True)
ax.requested_state = 1
ax.error = ax.motor.error = ax.encoder.error = 0
ax.motor.config.pre_calibrated = False
ax.encoder.config.pre_calibrated = False
time.sleep(0.2)
print("Requesting AXIS_STATE_FULL_CALIBRATION_SEQUENCE (state 3)...", flush=True)
ax.requested_state = 3
deadline = time.monotonic() + 30.0
while time.monotonic() < deadline:
    time.sleep(0.3)
    if ax.current_state == 1:
        break
print(f"Calibration finished: state={{ax.current_state}} err={{hex(ax.error)}} m_err={{hex(ax.motor.error)}} e_err={{hex(ax.encoder.error)}}", flush=True)
if ax.error != 0 or not ax.motor.is_calibrated or not ax.encoder.is_ready:
    raise RuntimeError(f"Calibration failed: err={{hex(ax.error)}} m={{hex(ax.motor.error)}} e={{hex(ax.encoder.error)}}")
r_val = ax.motor.config.phase_resistance
l_uh = ax.motor.config.phase_inductance * 1e6
off = ax.encoder.config.offset
print(f"Measured R={{r_val:.5f}} Ohm, L={{l_uh:.2f}} uH, offset={{off}}", flush=True)
if not (0.015 <= r_val <= 0.080 and 40.0 <= l_uh <= 160.0):
    raise RuntimeError(f"Measured R/L out of sane Dragonfly bounds (expected ~0.031 Ohm / ~89 uH) — refusing to save!")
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
"""

        def _cal_worker() -> None:
            env = dict(os.environ)
            env["DYLD_LIBRARY_PATH"] = "/opt/homebrew/lib"
            proc = subprocess.Popen(
                [str(LEGACY_PY), "-c", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=env,
            )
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
            with self.lock:
                self.cal_status["result"] = res_obj
                self.cal_status["running"] = False

        threading.Thread(target=_cal_worker, daemon=True).start()
        return {"ok": True, "started": True}

    def shutdown(self) -> None:
        self._stop_event.set()
        self.stop_proxy()
        self.stop_spin_monitor()
        with self.lock:
            if self.power_state == "LIFTED" and self.transport != "sim":
                cmd = "P 2" if self.transport == "cdc" else "P2"
                for _ in range(3):
                    self.send_raw(cmd, quiet=True)
            self.close_cdc()
            self.close_udp()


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
# HTTP Server + SSE
# ---------------------------------------------------------------------------

RIG = RigController()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _send_json(self, obj: Any, status: int = 200) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        n = int(self.headers.get("Content-Length", "0"))
        if n <= 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def do_GET(self) -> None:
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
                RIG._last_client_seen = time.monotonic()
            try:
                self.wfile.write(f"data: {json.dumps(RIG.get_snapshot())}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        snap = q.get(timeout=5.0)
                        self.wfile.write(f"data: {json.dumps(snap)}\n\n".encode("utf-8"))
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
        if not str(target).startswith(str(GUI_DIR.resolve())) or not target.is_file():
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
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json()

            if path == "/api/transport":
                res = RIG.configure_transport(
                    mode=body.get("mode", "sim"),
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
                res = RIG.power_command(body.get("action", "park"))
                self._send_json(res)
                return

            if path == "/api/pose":
                with RIG.lock:
                    RIG.axis_override = False
                    for k, (lo, hi) in POSE_LIMITS.items():
                        if k in body:
                            RIG.pose[k] = max(lo, min(hi, float(body[k])))
                    if "streaming" in body:
                        if body["streaming"]:
                            RIG.require_motion_armed("Continuous Streaming")
                        RIG.streaming = bool(body["streaming"])
                    if "stream_hz" in body:
                        RIG.stream_hz = max(5.0, min(60.0, float(body["stream_hz"])))
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/axes":
                RIG.require_bench_mode_if_hw("Direct Individual Axis Override")
                with RIG.lock:
                    RIG.axis_override = True
                    vals = body.get("axes_u16", [32767] * 6)
                    RIG.target_axes_u16 = [max(0, min(65535, int(v))) for v in vals[:6]]
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/tuning":
                with RIG.lock:
                    for k in ("vel_limit", "accel", "gain", "response", "rpm_gain", "travel"):
                        if k in body:
                            lo = 0 if k == "rpm_gain" else 10
                            RIG.tuning[k] = max(lo, min(100, int(body[k])))
                RIG.push_tuning()
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/tactile":
                with RIG.lock:
                    if "rpm" in body:
                        RIG.tactile["rpm"] = max(0, min(18000, int(body["rpm"])))
                    if "throttle" in body:
                        RIG.tactile["throttle"] = max(0.0, min(1.0, float(body["throttle"])))
                    if "bumps" in body and isinstance(body["bumps"], list):
                        RIG.tactile["bumps"] = [max(-10.0, min(10.0, float(x))) for x in body["bumps"][:4]]
                RIG.push_tactile()
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/test_move":
                RIG.require_bench_mode_if_hw("Single-Motor x Move")
                motor = int(body.get("motor", 0))
                if motor not in (0, 1):
                    raise ValueError("motor must be 0 or 1")
                pos = max(0.0, min(40000.0, float(body.get("pos", 0.0))))
                speed = max(100.0, min(5000.0, float(body.get("speed", 1000.0))))
                replies = RIG.send_raw(f"x {motor} {pos:.1f} {speed:.1f}", expect_reply=True)
                RIG.broadcast_state()
                self._send_json({"ok": True, "replies": replies})
                return

            if path == "/api/wave":
                mode = str(body.get("mode", "off"))
                if mode != "off":
                    RIG.require_motion_armed(f"Wave '{mode}'")
                    if mode == "axis_sweep":
                        RIG.require_bench_mode_if_hw("Axis 1-6 Sweep")
                with RIG.lock:
                    RIG.wave["mode"] = mode
                    if "amplitude" in body:
                        RIG.wave["amplitude"] = max(0.05, min(1.0, float(body["amplitude"])))
                    if "freq_hz" in body:
                        RIG.wave["freq_hz"] = max(0.05, min(1.0, float(body["freq_hz"])))
                    RIG.wave["t0"] = time.monotonic()
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/query":
                cmd = str(body.get("cmd", "c8")).strip()
                if not cmd:
                    raise ValueError("Empty command")
                if cmd not in READONLY_QUERY_ALLOWLIST:
                    RIG.require_motion_armed(f"Raw command '{cmd}'")
                    if cmd.startswith(("x ", "C 3")):
                        RIG.require_bench_mode_if_hw(f"Raw bench command '{cmd}'")
                replies = RIG.send_raw(cmd, expect_reply=True)
                RIG.broadcast_state()
                self._send_json({"ok": True, "replies": replies})
                return

            if path == "/api/proxy":
                if body.get("enabled"):
                    res = RIG.start_proxy(
                        listen_port=int(body.get("listen_port", 20109)),
                        forward=bool(body.get("forward", False)),
                        scale=float(body.get("scale", 0.5)),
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
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)


def main() -> int:
    ap = argparse.ArgumentParser(description="Dragonfly Mission Control web server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    def _sig(_signum: int, _frame: Any) -> None:
        print("\nShutting down Dragonfly Mission Control safely...")
        RIG.shutdown()
        os._exit(0)

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Dragonfly Mission Control running at http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    finally:
        RIG.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
