#!/usr/bin/env python3
"""
Dragonfly Mission Control — Local Web GUI Backend for the Insecta Tech Dragonfly 6-DOF Rig.

Zero external Python dependencies required for the web server, UDP, and USB CDC control.
Automatically uses the legacy odrive==0.4.12 venv (/tmp/odrive04-venv) when available for
deep Fibre v0.1 calibration and live hand-spin encoder monitoring.

Usage:
    python3 gui/server.py --port 8765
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


# ---------------------------------------------------------------------------
# 6-DOF Stewart Platform Inverse Kinematics (DragonFly.Mover geometry)
# L1=1030, L2=125 (base), L3=125, L4=1030 (platform), Middle=1025, Range=200
# ---------------------------------------------------------------------------

def _hexapod_anchors(long_span: float, short_span: float, phase_offset_deg: float) -> list[tuple[float, float, float]]:
    """Compute 6 anchor (x, y, 0) coordinates on a symmetric 3-arm hexapod ring."""
    # Circumradius R and half-angle alpha between paired joints on one arm:
    # Each of the 3 arms sits 120 deg apart; pairs are +/- alpha around arm center.
    # short_span = 2*R*sin(alpha), long_span = 2*R*sin(60 deg - alpha)
    # Solve tan(alpha) = (s / l) * sin(60) / (1 + (s / l) * cos(60))
    ratio = short_span / max(long_span, 1.0)
    s60 = math.sin(math.radians(60.0))
    c60 = math.cos(math.radians(60.0))
    alpha = math.atan2(ratio * s60, 1.0 + ratio * c60)
    r = short_span / (2.0 * math.sin(alpha))
    pts: list[tuple[float, float, float]] = []
    # Axis 1-2: Rear arm (180 deg), Axis 3-4: Front-Right (-60 deg), Axis 5-6: Front-Left (+60 deg)
    arm_angles = [180.0, -60.0, 60.0]
    for arm_deg in arm_angles:
        base_rad = math.radians(arm_deg + phase_offset_deg)
        pts.append((r * math.cos(base_rad - alpha), r * math.sin(base_rad - alpha), 0.0))
        pts.append((r * math.cos(base_rad + alpha), r * math.sin(base_rad + alpha), 0.0))
    return pts


BASE_PTS = _hexapod_anchors(1030.0, 125.0, 0.0)
# Platform joints are rotated 60 deg relative to base arms (standard Stewart platform)
PLAT_PTS = _hexapod_anchors(1030.0, 125.0, 60.0)
# Pair platform joints so each actuator connects base[i] -> plat[(i+5)%6] or closest neighbor
_PLAT_ORDERED = [PLAT_PTS[5], PLAT_PTS[0], PLAT_PTS[1], PLAT_PTS[2], PLAT_PTS[3], PLAT_PTS[4]]
NOMINAL_LENGTH = 1025.0
HALF_STROKE_MM = 200.0  # DragonFly.Mover Range=200 -> +/-200 mm around Middle=1025 mm


def _nominal_z() -> float:
    b0 = BASE_PTS[0]
    p0 = _PLAT_ORDERED[0]
    dx = p0[0] - b0[0]
    dy = p0[1] - b0[1]
    d2 = dx * dx + dy * dy
    return math.sqrt(max(100.0, NOMINAL_LENGTH * NOMINAL_LENGTH - d2))


NOMINAL_Z = _nominal_z()


def compute_ik(pose: dict[str, float]) -> dict[str, Any]:
    """
    Compute 6 actuator lengths (mm) and 16-bit Insecta targets (0..65535) from 6-DOF pose:
      surge, sway, heave in mm; roll, pitch, yaw in degrees.
    """
    sx = float(pose.get("surge", 0.0))
    sy = float(pose.get("sway", 0.0))
    sz = float(pose.get("heave", 0.0))
    rx = math.radians(float(pose.get("roll", 0.0)))
    ry = math.radians(float(pose.get("pitch", 0.0)))
    rz = math.radians(float(pose.get("yaw", 0.0)))

    cx, sx_r = math.cos(rx), math.sin(rx)
    cy, sy_r = math.cos(ry), math.sin(ry)
    cz, sz_r = math.cos(rz), math.sin(rz)

    # R = Rz * Ry * Rx
    r00 = cz * cy
    r01 = cz * sy_r * sx_r - sz_r * cx
    r02 = cz * sy_r * cx + sz_r * sx_r
    r10 = sz_r * cy
    r11 = sz_r * sy_r * sx_r + cz * cx
    r12 = sz_r * sy_r * cx - cz * sx_r
    r20 = -sy_r
    r21 = cy * sx_r
    r22 = cy * cx

    lengths_mm: list[float] = []
    u16_targets: list[int] = []
    plat_world: list[list[float]] = []
    clamped = False

    for i in range(6):
        px, py, pz = _PLAT_ORDERED[i]
        wx = r00 * px + r01 * py + r02 * pz + sx
        wy = r10 * px + r11 * py + r12 * pz + sy
        wz = r20 * px + r21 * py + r22 * pz + NOMINAL_Z + sz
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
# Hardware Transports (UDP Broadcast, USB CDC Serial, Dry-Run Sim)
# ---------------------------------------------------------------------------

class RigController:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.transport = "sim"  # sim | udp | cdc
        self.udp_target_ip = "255.255.255.255"
        self.udp_port = 20108
        self.udp_bind_ip = "0.0.0.0"
        self.cdc_port = ""
        self.cdc_fd: int | None = None
        self.udp_sock: socket.socket | None = None

        self.power_state = "PARKED"  # PARKED | LIFTED | PAUSED | ESTOPPED
        self.pose = {"surge": 0.0, "sway": 0.0, "heave": 0.0, "roll": 0.0, "pitch": 0.0, "yaw": 0.0}
        self.axis_override = False
        self.axes_u16 = [32767] * 6
        self.tuning = {
            "vel_limit": 50,
            "accel": 50,
            "gain": 50,
            "response": 50,
            "rpm_gain": 0,
            "travel": 50,
        }
        self.tactile = {"rpm": 0, "throttle": 0.0, "bumps": [0.0, 0.0, 0.0, 0.0]}
        self.stream_hz = 20.0
        self.streaming = False

        self.wave = {"mode": "off", "amplitude": 0.35, "freq_hz": 0.35, "t0": 0.0}

        # Wire log ring buffer
        self.wire_log: list[dict[str, Any]] = []
        self.last_parsed: dict[str, Any] = {}

        # FlyPT Mover UDP proxy
        self.proxy_running = False
        self.proxy_listen_port = 20109
        self.proxy_forward = False
        self.proxy_scale = 0.5  # 50% safe travel scaling default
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

        # SSE subscribers
        self.subscribers: list[queue.Queue] = []

        # Background motion/stream thread
        self._stop_event = threading.Event()
        self._worker = threading.Thread(target=self._loop, daemon=True)
        self._worker.start()

    # -- Logging & SSE --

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
            axes = list(self.axes_u16) if self.axis_override else ik["u16"]
            return {
                "ts": round(time.time(), 3),
                "transport": self.transport,
                "udp_target_ip": self.udp_target_ip,
                "udp_port": self.udp_port,
                "udp_bind_ip": self.udp_bind_ip,
                "cdc_port": self.cdc_port,
                "cdc_open": self.cdc_fd is not None,
                "power_state": self.power_state,
                "pose": dict(self.pose),
                "axis_override": self.axis_override,
                "axes_u16": axes,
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
                self.log_wire("SYS", f"UDP transport ready -> {self.udp_target_ip}:{self.udp_port} (bind {self.udp_bind_ip})")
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
                self.log_wire("SYS", f"USB CDC serial open -> {self.cdc_port}")
            else:
                self.log_wire("SYS", "Simulation / Dry-Run mode active (no hardware output)")
        self.broadcast_state()
        return {"ok": True, "transport": self.transport, "cdc_port": self.cdc_port}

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
                self.wave["mode"] = "off"
                self.streaming = False
                self.proxy_forward = False
                self.power_state = "ESTOPPED"
                # P 1 (immediate freeze) on ODrive UART + P2 if UDP bridge
                cmd = "P 1" if self.transport == "cdc" else "P2"
                self.send_raw(cmd)
            elif action == "park":
                self.wave["mode"] = "off"
                self.streaming = False
                self.power_state = "PARKED"
                cmd = "P 2" if self.transport == "cdc" else "P2"
                self.send_raw(cmd)
            elif action == "lift":
                self.power_state = "LIFTED"
                cmd = "P 3" if self.transport == "cdc" else "P3"
                self.send_raw(cmd)
            elif action == "pause":
                self.wave["mode"] = "off"
                self.streaming = False
                self.power_state = "PAUSED"
                self.send_raw("P 1")
            elif action == "resume":
                self.power_state = "LIFTED"
                self.send_raw("P 0")
            else:
                raise ValueError(f"Unknown power action: {action}")
        self.broadcast_state()
        return {"ok": True, "power_state": self.power_state}

    def send_motion_frame(self, quiet: bool = True) -> None:
        with self.lock:
            if self.power_state != "LIFTED":
                return
            axes = list(self.axes_u16) if self.axis_override else compute_ik(self.pose)["u16"]
            t = self.tuning
            tac = self.tactile
            if self.transport in ("udp", "sim"):
                # Full 14-value DragonFly UDP bridge frame
                rpm14 = max(0, min(16383, int(tac["rpm"])))
                acc100 = max(0, min(100, int(round(tac["throttle"] * 100.0))))
                frame = (
                    f"A {axes[0]} {axes[1]} {axes[2]} {axes[3]} {axes[4]} {axes[5]} "
                    f"{rpm14} {acc100} {int(t['vel_limit'])} {int(t['accel'])} "
                    f"{int(t['gain'])} {int(t['response'])} {int(t['rpm_gain'])} {int(t['travel'])}"
                )
                self.send_raw(frame, expect_reply=False, quiet=quiet)
            elif self.transport == "cdc":
                # Direct ODrive UART4/CDC format: A <1..6> <u16>
                for idx, val in enumerate(axes, start=1):
                    self.send_raw(f"A {idx} {val}", expect_reply=False, quiet=quiet)

    def push_tuning(self) -> None:
        with self.lock:
            t = self.tuning
            if self.transport == "cdc":
                cmd = f"G 0 {t['vel_limit']} {t['accel']} {t['gain']} {t['response']} {t['rpm_gain']} {t['travel']}"
                self.send_raw(cmd)
            elif self.power_state == "LIFTED":
                self.send_motion_frame(quiet=False)

    def push_tactile(self) -> None:
        with self.lock:
            tac = self.tactile
            if self.transport == "cdc":
                self.send_raw(f"T 48 {tac['rpm']} 0 0 0")
                self.send_raw(f"E2 {tac['throttle']:.3f}")
                b = tac["bumps"]
                self.send_raw(f"T 100 {b[0]:.3f} {b[1]:.3f} {b[2]:.3f} {b[3]:.3f}")
            elif self.power_state == "LIFTED":
                self.send_motion_frame(quiet=False)

    # -- Background Loop (Wave Generator + Streaming + SSE Push) --

    def _loop(self) -> None:
        last_sse = 0.0
        last_stream = 0.0
        while not self._stop_event.is_set():
            now = time.monotonic()
            should_stream = False
            with self.lock:
                mode = self.wave["mode"]
                if mode != "off" and self.power_state == "LIFTED":
                    dt = now - self.wave["t0"]
                    amp = max(0.0, min(1.0, float(self.wave["amplitude"])))
                    w = 2.0 * math.pi * max(0.05, min(2.0, float(self.wave["freq_hz"])))
                    s = math.sin(w * dt)
                    c = math.cos(w * dt)
                    self.axis_override = False
                    if mode == "heave_sine":
                        self.pose = {"surge": 0, "sway": 0, "heave": s * 80.0 * amp, "roll": 0, "pitch": 0, "yaw": 0}
                    elif mode == "roll_rock":
                        self.pose = {"surge": 0, "sway": 0, "heave": 0, "roll": s * 10.0 * amp, "pitch": 0, "yaw": 0}
                    elif mode == "pitch_nod":
                        self.pose = {"surge": 0, "sway": 0, "heave": 0, "roll": 0, "pitch": s * 10.0 * amp, "yaw": 0}
                    elif mode == "circle_orbit":
                        self.pose = {"surge": c * 60.0 * amp, "sway": s * 60.0 * amp, "heave": 0, "roll": s * 6.0 * amp, "pitch": c * 6.0 * amp, "yaw": 0}
                    elif mode == "axis_sweep":
                        self.axis_override = True
                        active = int(dt * 0.5) % 6
                        self.axes_u16 = [32767] * 6
                        self.axes_u16[active] = int(32767 + s * 12000 * amp)
                    should_stream = True
                elif self.streaming and self.power_state == "LIFTED":
                    should_stream = True
                interval = 1.0 / max(5.0, min(100.0, float(self.stream_hz)))

            if should_stream and (now - last_stream) >= interval:
                self.send_motion_frame(quiet=True)
                last_stream = now

            if (now - last_sse) >= 0.08:
                self.broadcast_state()
                last_sse = now

            time.sleep(0.01)

    # -- FlyPT Mover UDP Relay Proxy --

    def start_proxy(self, listen_port: int, forward: bool, scale: float) -> dict[str, Any]:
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
            try:
                while not self._proxy_stop.is_set():
                    r, _, _ = select.select([sock], [], [], 0.1)
                    if not r:
                        continue
                    data, _addr = sock.recvfrom(2048)
                    text = data.decode("ascii", "ignore").strip()
                    if not text:
                        continue
                    with self.lock:
                        self.proxy_packets += 1
                        self.proxy_last_frame = text
                        fwd = self.proxy_forward
                        sc = self.proxy_scale
                        estopped = self.power_state == "ESTOPPED"
                        # Parse A <6 axes> ... to update live 3D visualizer
                        parts = text.split()
                        if len(parts) >= 7 and parts[0] == "A":
                            try:
                                raw_axes = [int(float(parts[i])) for i in range(1, 7)]
                                scaled = [
                                    max(0, min(65535, int(32767 + (v - 32767) * sc)))
                                    for v in raw_axes
                                ]
                                self.axis_override = True
                                self.axes_u16 = scaled
                                if fwd and not estopped:
                                    parts[1:7] = [str(v) for v in scaled]
                                    self.send_raw(" ".join(parts), quiet=True)
                            except ValueError:
                                pass
                        elif text in ("P3", "P2", "P 3", "P 2", "P 1", "P 0") and fwd and not estopped:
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
        # Close CDC handle first so USB isn't contended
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
print(f"Measured R={{ax.motor.config.phase_resistance:.5f}} Ohm, L={{ax.motor.config.phase_inductance*1e6:.2f}} uH, offset={{ax.encoder.config.offset}}", flush=True)
# Fix Jon's July 2021 PDF typo: set BOTH motor AND encoder pre_calibrated = True!
ax.motor.config.pre_calibrated = True
ax.encoder.config.pre_calibrated = True
if {bool(enable_startup)}:
    ax.config.startup_motor_calibration = False
    ax.config.startup_encoder_offset_calibration = False
    ax.config.startup_encoder_index_search = True
    ax.config.startup_closed_loop_control = True
    ax.config.startup_sensorless_control = False
    print("Enabled startup_encoder_index_search + startup_closed_loop_control.", flush=True)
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
    "R": ax.motor.config.phase_resistance,
    "L_uH": ax.motor.config.phase_inductance * 1e6,
    "offset": ax.encoder.config.offset,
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
                self.send_raw("P 2" if self.transport == "cdc" else "P2")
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
        pass  # Keep console clean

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
        parsed = urlparse(self.path)
        path = parsed.path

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
            try:
                # Send initial snapshot immediately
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

        # Static files from gui/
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

            if path == "/api/power":
                res = RIG.power_command(body.get("action", "park"))
                self._send_json(res)
                return

            if path == "/api/pose":
                with RIG.lock:
                    RIG.axis_override = False
                    for k in ("surge", "sway", "heave", "roll", "pitch", "yaw"):
                        if k in body:
                            RIG.pose[k] = float(body[k])
                    if "streaming" in body:
                        RIG.streaming = bool(body["streaming"])
                    if "stream_hz" in body:
                        RIG.stream_hz = max(5.0, min(100.0, float(body["stream_hz"])))
                RIG.send_motion_frame(quiet=True)
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/axes":
                with RIG.lock:
                    RIG.axis_override = True
                    vals = body.get("axes_u16", [32767] * 6)
                    RIG.axes_u16 = [max(0, min(65535, int(v))) for v in vals[:6]]
                RIG.send_motion_frame(quiet=True)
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
                        RIG.tactile["bumps"] = [float(x) for x in body["bumps"][:4]]
                RIG.push_tactile()
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/test_move":
                motor = int(body.get("motor", 0))
                if motor not in (0, 1):
                    raise ValueError("motor must be 0 or 1")
                pos = max(0.0, min(140000.0, float(body.get("pos", 0.0))))
                speed = max(50.0, min(20000.0, float(body.get("speed", 500.0))))
                replies = RIG.send_raw(f"x {motor} {pos:.1f} {speed:.1f}", expect_reply=True)
                RIG.broadcast_state()
                self._send_json({"ok": True, "replies": replies})
                return

            if path == "/api/wave":
                with RIG.lock:
                    RIG.wave["mode"] = str(body.get("mode", "off"))
                    if "amplitude" in body:
                        RIG.wave["amplitude"] = max(0.05, min(1.0, float(body["amplitude"])))
                    if "freq_hz" in body:
                        RIG.wave["freq_hz"] = max(0.05, min(1.5, float(body["freq_hz"])))
                    RIG.wave["t0"] = time.monotonic()
                RIG.broadcast_state()
                self._send_json({"ok": True})
                return

            if path == "/api/query":
                cmd = str(body.get("cmd", "c8")).strip()
                if not cmd:
                    raise ValueError("Empty command")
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
                    enable_startup=bool(body.get("enable_startup", True)),
                    confirmed_safe=bool(body.get("confirmed_safe", False)),
                )
                self._send_json(res)
                return

            self._send_json({"ok": False, "error": f"Unknown endpoint {path}"}, status=404)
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
