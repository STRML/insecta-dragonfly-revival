#!/usr/bin/env python3
"""
Stateful Safety Fuzzer & Regression Test Suite for Dragonfly Mission Control
(gui/server.py).

Zero real hardware required, and hw_guard refuses it before gui.server is even imported:
  - MockUDPReceiver: real loopback UDP socket capturing every packet with monotonic timestamps.
  - MockCDCReceiver: real POSIX PTY simulating a USB CDC board, or a socketpair in a sandbox that denies PTYs.
  - LiveServerHarness: real QuietThreadingHTTPServer on 127.0.0.1 ephemeral port + SSE client.
  - FirmwareWorld: the real RigController wired to three simulated 0.4.8-dev boards in virtual time. Every step checks
    that a rig the server believes is down really is down, and that no command tripped a firmware hazard.

Run with zero third-party dependencies:
    python3 -m unittest -v tests/test_gui_safety.py
"""

from __future__ import annotations

import http.client
import io
import ipaddress
import itertools
import json
import math
import os
import queue
import random
import re
import select
import socket
import struct
import sys
import tempfile
import termios
import threading
import time
import unittest
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests import hw_guard  # noqa: E402

hw_guard.install()
os.environ["INSECTA_NO_HARDWARE"] = "1"

from gui import server  # noqa: E402
from tests.fake_odrive_048 import BOARD_SPECS, FakeClock, FakeODriveCluster  # noqa: E402

BOARD_SERIALS = dict(BOARD_SPECS)
CDC_BOARD = 122
LIFT_G = "G 0 100 40 50 50 0 100"


def config_reply(board: int) -> str:
    return f"D1 T1001 0 4 4096 1 1 25 15 70 1.25 30 150 1 1 {sorted(BOARD_SERIALS).index(board)} 600"


def board_replies(cmd: str, board: int) -> list[bytes]:
    if cmd == "c8":
        return [f"D1 T999 0 {BOARD_SERIALS[board]}\r\n".encode()]
    if cmd.startswith("C 8 "):
        return [f"{config_reply(board)}\r\n".encode()]
    return [b"D1 T1010 0 0 100.0 1000.0\r\n"] if cmd.startswith("x ") else []


# ---------------------------------------------------------------------------
# Mock Hardware Receivers (Loopback UDP + POSIX PTY USB CDC)
# ---------------------------------------------------------------------------

class MockUDPReceiver:
    """Real loopback UDP socket capturing every datagram as (monotonic_ts, raw_bytes)."""

    def __init__(self, auto_reply: bool = True) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.setblocking(False)
        self.port: int = self.sock.getsockname()[1]
        self.auto_reply = auto_reply

        self._lock = threading.Lock()
        self._packets: list[tuple[float, bytes]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                r, _, _ = select.select([self.sock], [], [], 0.02)
            except (OSError, ValueError):
                break
            if not r:
                continue
            try:
                data, addr = self.sock.recvfrom(4096)
            except OSError:
                break
            ts = time.monotonic()
            with self._lock:
                self._packets.append((ts, data))
            if self.auto_reply:
                cmd = data.decode("ascii", "ignore").strip()
                for board in BOARD_SERIALS:
                    for reply in board_replies(cmd, board):
                        try:
                            self.sock.sendto(reply, addr)
                        except OSError:
                            pass

    def snapshot(self) -> list[tuple[float, bytes]]:
        with self._lock:
            return list(self._packets)

    def count(self) -> int:
        with self._lock:
            return len(self._packets)

    def clear(self) -> None:
        with self._lock:
            self._packets.clear()

    def lines(self, start_idx: int = 0) -> list[tuple[float, str]]:
        with self._lock:
            sliced = self._packets[start_idx:]
        return [(ts, raw.decode("ascii", "replace").strip()) for ts, raw in sliced]

    def commands(self, start_idx: int = 0) -> list[str]:
        """Every firmware line, also from datagrams that carry several."""
        return [ln for _, datagram in self.lines(start_idx) for ln in datagram.split("\r")]

    def wait_for(self, predicate: Callable[[list[tuple[float, bytes]]], bool], timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate(self.snapshot()):
                return True
            time.sleep(0.01)
        return predicate(self.snapshot())

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)
        try:
            self.sock.close()
        except OSError:
            pass


class DupStream:
    """A fresh handle on one end of a CDC stream, so closing one session does not unplug the board."""

    def __init__(self, fd: int) -> None:
        self.fd = os.dup(fd)

    def fileno(self) -> int:
        return self.fd

    def close(self) -> None:
        os.close(self.fd)


class MockCDCReceiver:
    """USB CDC board on a POSIX PTY (captures every CR line). Sandboxes that deny PTYs get a socketpair instead."""

    def __init__(self, auto_reply: bool = True) -> None:
        self.serial_factory: Callable[[str], DupStream] | None = None
        self.auto_reply = auto_reply
        try:
            self.master_fd, self.slave_fd = os.openpty()
        except PermissionError:
            self._open_socketpair()
        else:
            self._open_pty()
        os.set_blocking(self.master_fd, False)

        self._lock = threading.Lock()
        self._lines: list[tuple[float, bytes]] = []
        self._partial = bytearray()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _open_pty(self) -> None:
        self.slave_path = os.ttyname(self.slave_fd)
        attrs = termios.tcgetattr(self.slave_fd)  # Raw mode right away, so nothing echoes before the server opens it
        attrs[0] = attrs[1] = attrs[3] = 0
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        termios.tcsetattr(self.slave_fd, termios.TCSANOW, attrs)

    def _open_socketpair(self) -> None:
        board, host = socket.socketpair()
        self.master_fd, self.slave_fd = board.detach(), host.detach()
        os.set_blocking(self.slave_fd, False)
        self.slave_path = "socketpair"
        self.serial_factory = lambda _port: DupStream(self.slave_fd)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                r, _, _ = select.select([self.master_fd], [], [], 0.02)
            except (OSError, ValueError):
                break
            if not r:
                continue
            try:
                chunk = os.read(self.master_fd, 4096)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not chunk:
                time.sleep(0.01)
                continue
            ts = time.monotonic()
            completed: list[bytes] = []
            with self._lock:
                self._partial.extend(chunk)
                while True:
                    idx = self._partial.find(b"\r")
                    if idx < 0:
                        break
                    frame = bytes(self._partial[: idx + 1])
                    del self._partial[: idx + 1]
                    self._lines.append((ts, frame))
                    completed.append(frame)
            if self.auto_reply:
                for frame in completed:
                    for reply in board_replies(frame.decode("ascii", "ignore").strip(), CDC_BOARD):
                        try:
                            os.write(self.master_fd, reply)
                        except OSError:
                            pass

    def snapshot(self) -> list[tuple[float, bytes]]:
        with self._lock:
            return list(self._lines)

    def count(self) -> int:
        with self._lock:
            return len(self._lines)

    def lines(self, start_idx: int = 0) -> list[tuple[float, str]]:
        with self._lock:
            sliced = self._lines[start_idx:]
        return [(ts, raw.decode("ascii", "replace").strip()) for ts, raw in sliced]

    def has_partial_bytes(self) -> bytes:
        with self._lock:
            return bytes(self._partial)

    def clear(self) -> None:
        with self._lock:
            self._lines.clear()
            self._partial.clear()

    def wait_for(self, predicate: Callable[[list[tuple[float, bytes]]], bool], timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate(self.snapshot()):
                return True
            time.sleep(0.01)
        return predicate(self.snapshot())

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)
        for fd in (self.master_fd, self.slave_fd):
            try:
                os.close(fd)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Live HTTP Server + SSE Test Harness
# ---------------------------------------------------------------------------

class SSEClient:
    """Real HTTP GET /api/events client keeping an active SSE subscription open."""

    def __init__(self, host: str, port: int) -> None:
        self.sock = socket.create_connection((host, port), timeout=5.0)
        req = (
            f"GET /api/events HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Accept: text/event-stream\r\n"
            f"\r\n"
        ).encode("ascii")
        self.sock.sendall(req)
        self.sock.settimeout(0.2)

        self.connected = threading.Event()
        self.events: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._drain, daemon=True)
        self._thread.start()
        if not self.connected.wait(timeout=3.0):
            self.close()
            raise RuntimeError("SSE client failed to receive initial event")

    def _drain(self) -> None:
        buf = b""
        header_done = False
        while not self._stop.is_set():
            try:
                chunk = self.sock.recv(8192)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            if not header_done:
                idx = buf.find(b"\r\n\r\n")
                if idx >= 0:
                    header_done = True
                    buf = buf[idx + 4 :]
            if header_done:
                while b"\n\n" in buf:
                    msg, buf = buf.split(b"\n\n", 1)
                    for line in msg.decode("utf-8", "ignore").splitlines():
                        if line.startswith("data: "):
                            try:
                                self.events.append(json.loads(line[6:], parse_constant=_reject_constant))
                                self.connected.set()
                            except ValueError:
                                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)


def _reject_constant(token: str) -> None:
    raise AssertionError(f"Response is not strict JSON: {token}")


class HttpFront:
    """The real HTTP server in front of one RigController. Checks security headers and strict JSON on every response."""

    def __init__(self, rig: server.RigController) -> None:
        self.rig = rig
        self.httpd = server.QuietThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port: int = self.httpd.server_address[1]
        self._patches = [
            mock.patch.object(server, name, value) for name, value in (
                ("RIG", rig), ("ALLOW_REMOTE_UNSAFE", False), ("ALLOWED_HOSTS", set()), ("ALLOWED_ORIGINS", set()))
        ]
        for patch in self._patches:
            patch.start()
        server._allow_local_urls("127.0.0.1", self.port)
        self._srv_thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._srv_thread.start()

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        headers: dict[str, str] | None = None,
        include_token: bool = True,
        raw_body: bytes | None = None,
        timeout: float = 5.0,
    ) -> tuple[int, Any, dict[str, str]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            hdrs: dict[str, str] = {
                "Host": f"127.0.0.1:{self.port}",
                "Origin": f"http://127.0.0.1:{self.port}",
                "Sec-Fetch-Site": "same-origin",
            }
            if method == "POST":
                hdrs["Content-Type"] = "application/json"
            if include_token:
                hdrs["X-Dragonfly-Token"] = server.SESSION_TOKEN
            if headers:
                for k, v in headers.items():
                    if v is None:
                        hdrs.pop(k, None)
                    else:
                        hdrs[k] = v

            payload: bytes | None = raw_body
            if payload is None and body is not None:
                payload = json.dumps(body).encode("utf-8")
            elif payload is None and method == "POST":
                payload = b"{}"

            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
            guard = (resp_hdrs.get("x-frame-options"), resp_hdrs.get("x-content-type-options"))
            assert guard == ("DENY", "nosniff"), f"{method} {path} lacks the security headers: {resp_hdrs}"
            ctype = resp_hdrs.get("content-type", "")
            parsed: Any
            if "application/json" in ctype:
                parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
            else:
                parsed = raw
            return resp.status, parsed, resp_hdrs
        finally:
            conn.close()

    def post(self, path: str, body: Any = None, **kwargs: Any) -> tuple[int, Any]:
        status, parsed, _ = self.request("POST", path, body=body, **kwargs)
        return status, parsed

    def get(self, path: str, **kwargs: Any) -> tuple[int, Any, dict[str, str]]:
        return self.request("GET", path, **kwargs)

    def state(self) -> dict[str, Any]:
        status, body, _ = self.get("/api/state")
        assert status == 200 and isinstance(body, dict), f"GET /api/state failed: {status} {body}"
        return body

    def heartbeat(self) -> None:
        status, _ = self.post("/api/heartbeat", {})
        assert status == 200

    def confirm_parked(self) -> None:
        """What an operator does on a fresh server once they have seen that the rig is down."""
        status, body = self.post("/api/safety", {"confirm_parked": True})
        assert status == 200, body

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._srv_thread.join(timeout=2.0)
        for patch in self._patches:
            patch.stop()


class LiveServerHarness(HttpFront):
    """HttpFront over a fresh RigController with a MockUDPReceiver and a MockCDCReceiver to talk to."""

    def __init__(self, start_sse: bool = True) -> None:
        self.udp = MockUDPReceiver()
        self.cdc = MockCDCReceiver()
        super().__init__(server.RigController(allow_test_cdc=True, serial_factory=self.cdc.serial_factory))
        self.all_wire_logs: list[tuple[str, str]] = []
        self._log_lock = threading.Lock()
        orig_log_wire = self.rig.log_wire

        def _spy_log_wire(direction: str, payload: str, parsed: dict[str, Any] | None = None) -> None:
            with self._log_lock:
                self.all_wire_logs.append((direction, payload))
            orig_log_wire(direction, payload, parsed)

        self.rig.log_wire = _spy_log_wire  # type: ignore[method-assign]
        self.sse_clients: list[SSEClient] = []
        if start_sse:
            self.open_sse()
            self.heartbeat()

    def open_sse(self) -> SSEClient:
        cli = SSEClient("127.0.0.1", self.port)
        self.sse_clients.append(cli)
        return cli

    def close_all_sse(self) -> None:
        for cli in list(self.sse_clients):
            cli.close()
        self.sse_clients.clear()

    def configure_udp(self) -> tuple[int, Any]:
        return self.post("/api/transport", {
            "mode": "udp",
            "udp_target_ip": "127.0.0.1",
            "udp_port": self.udp.port,
            "udp_bind_ip": "127.0.0.1",
        })

    def configure_cdc(self) -> tuple[int, Any]:
        return self.post("/api/transport", {
            "mode": "cdc",
            "cdc_port": self.cdc.slave_path,
        })

    def settle_lift_now(self) -> None:
        """Advance lift_ready_at slightly into the past so _loop naturally transitions LIFTING -> LIFTED."""
        with self.rig.lock:
            if self.rig.power_state == "LIFTING":
                self.rig.lift_ready_at = time.monotonic() - 0.01
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            with self.rig.lock:
                if self.rig.power_state != "LIFTING":
                    break
            time.sleep(0.01)
        # Allow the post-lift A -> 20ms -> P0 charge_pump unlatch burst to finish
        while time.monotonic() < deadline and self.rig.armed and self.rig._unlatch_pending:
            time.sleep(0.01)
        time.sleep(0.05)

    def settle_descent_now(self) -> None:
        """Fast-forward every timed P 2 descent. A board that is raised with no Park running stays raised."""
        with self.rig.lock:
            now = time.monotonic()
            for board, down_at in self.rig.down_at.items():
                if now < down_at < math.inf:
                    self.rig.down_at[board] = now - 0.01
        time.sleep(0.05)

    def land_and_confirm(self) -> None:
        """Bring a rig in any stopped state back to a confirmed Park, for tests that start over."""
        self.settle_descent_now()
        status, body = self.post("/api/safety", {"armed": False})
        assert status == 200, body
        self.confirm_parked()

    def worker_loop_exceptions(self) -> list[str]:
        with self._log_lock:
            return [msg for d, msg in self.all_wire_logs if "Worker loop exception" in msg]

    def close(self) -> None:
        self.close_all_sse()
        self.rig.shutdown()
        super().close()
        self.udp.close()
        self.cdc.close()


# ---------------------------------------------------------------------------
# Wire-Level Parsers & Physical Invariant Validators
# ---------------------------------------------------------------------------

def parse_g0_cmd(line: str) -> dict[str, Any] | None:
    parts = line.strip().split()
    if len(parts) < 2 or parts[0] != "G" or parts[1] != "0":
        return None
    if len(parts) != 8:
        return {"malformed": True, "raw": line}
    try:
        vals = [int(float(x)) for x in parts[2:]]
    except ValueError:
        return {"malformed": True, "raw": line}
    return {
        "malformed": False,
        "vel_limit": vals[0],
        "accel": vals[1],
        "gain": vals[2],
        "response": vals[3],
        "rpm_gain": vals[4],
        "travel": vals[5],
    }


def parse_udp_a_frame(cmd: str) -> dict[str, Any] | None:
    """
    Parse a native USR-TCP232-T2 UDP datagram carrying A 1..6 <u16> CR-delimited lines
    (with an optional leading G 0 100 ... tuning line when emitted by the FlyPT proxy).
    """
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", cmd.strip()) if ln.strip()]
    if not lines:
        return None
    g_info: dict[str, Any] | None = None
    a_lines: list[str] = []
    for ln in lines:
        if ln.startswith("G 0 "):
            g_info = parse_g0_cmd(ln)
            if g_info is None or g_info.get("malformed"):
                return {"malformed": True, "raw": cmd}
        elif ln.startswith("A "):
            a_lines.append(ln)
        else:
            return None
    if not a_lines:
        return None
    if len(a_lines) != 6:
        return {"malformed": True, "raw": cmd}
    axes: list[int] = []
    for expected_idx, ln in enumerate(a_lines, start=1):
        parts = ln.split()
        if len(parts) != 3 or parts[0] != "A":
            return {"malformed": True, "raw": cmd}
        try:
            ax_id = int(parts[1])
            val = int(parts[2])
        except ValueError:
            return {"malformed": True, "raw": cmd}
        if ax_id != expected_idx:
            return {"malformed": True, "raw": cmd}
        axes.append(val)
    res: dict[str, Any] = {"malformed": False, "axes": axes}
    if g_info is not None:
        res.update(g_info)
    return res


def is_x_move_cmd(cmd: str) -> bool:
    for ln in re.split(r"[\r\n]+", cmd.strip()):
        s = ln.strip().lower()
        if s == "x" or s.startswith("x "):
            return True
    return False


def is_a_frame_cmd(cmd: str) -> bool:
    for ln in re.split(r"[\r\n]+", cmd.strip()):
        s = ln.strip()
        if s.startswith("A ") or s == "A" or s.startswith("a "):
            return True
    return False


def assert_zero_x_on_udp(test: unittest.TestCase, udp_packets: list[tuple[float, bytes]]) -> None:
    bad = [raw.decode("ascii", "replace") for _, raw in udp_packets if is_x_move_cmd(raw.decode("ascii", "replace"))]
    test.assertEqual(bad, [], f"INVARIANT VIOLATION: 'x' move(s) transmitted over UDP: {bad[:5]}")


def assert_udp_a_frame_bounds(test: unittest.TestCase, parsed: dict[str, Any], raw: str) -> None:
    test.assertFalse(parsed.get("malformed", False), f"Malformed UDP A-frame on wire: {raw!r}")
    for i, v in enumerate(parsed["axes"]):
        test.assertTrue(0 <= v <= 65535, f"Axis {i+1} out of u16 bounds in {raw!r}")
    if "vel_limit" in parsed:
        test.assertEqual(parsed["vel_limit"], 100, f"UDP G 0 must pin vel_limit=100 (0x0802068a vdiv bug) in {raw!r}")
        for k in ("accel", "gain", "response"):
            test.assertTrue(10 <= parsed[k] <= 100, f"Gain {k}={parsed[k]} out of bounds in {raw!r}")
        test.assertTrue(20 <= parsed["travel"] <= 100, f"Travel {parsed['travel']} out of [20, 100] in {raw!r}")
        test.assertTrue(0 <= parsed["rpm_gain"] <= 100, f"rpm_gain out of bounds in {raw!r}")


def check_slew_sequence(
    a_frames: list[tuple[float, list[int], float]],
    jitter_s: float = 0.035,
    abs_tol: float = 15.0,
) -> list[str]:
    """
    Validate consecutive A-frames [(ts, axes[6], max_slew_u16_per_sec), ...] within a single live segment.
    Returns list of violation strings (empty means pass).
    """
    violations: list[str] = []
    for idx in range(1, len(a_frames)):
        t1, ax1, slew1 = a_frames[idx - 1]
        t2, ax2, slew2 = a_frames[idx]
        dt = max(0.0, t2 - t1)
        slew_cap = max(slew1, slew2)
        allowed = slew_cap * (dt + jitter_s) + abs_tol
        deltas = [abs(ax2[i] - ax1[i]) for i in range(6)]
        max_delta = max(deltas)
        if max_delta > allowed:
            violations.append(
                f"frame[{idx-1}->{idx}] dt={dt:.4f}s max_delta={max_delta} > allowed={allowed:.1f} "
                f"(slew={slew_cap:.0f} u16/s) ax1={ax1} ax2={ax2}"
            )
    return violations


def allocate_free_udp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---------------------------------------------------------------------------
# Module Setup/Teardown (Shut down import-time default RIG cleanly)
# ---------------------------------------------------------------------------

def setUpModule() -> None:
    server.RIG.shutdown()


# ---------------------------------------------------------------------------
# 1. Security & HTTP Protocol Hardening Regression Tests
# ---------------------------------------------------------------------------

class TestSecurityAndProtocolHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.h = LiveServerHarness(start_sse=True)

    def tearDown(self) -> None:
        self.h.close()

    def test_static_allowlist_and_token_injection(self) -> None:
        status, raw, hdrs = self.h.get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", hdrs.get("content-type", ""))
        html = raw.decode("utf-8")
        self.assertIn(f'<meta name="df-token" content="{server.SESSION_TOKEN}">', html)

        for allowed in ("/index.html", "/app.js", "/styles.css"):
            st, _, _ = self.h.get(allowed)
            self.assertEqual(st, 200, f"Expected 200 for {allowed}")

        for forbidden in (
            "/server.py",
            "/INDEX.HTML",
            "/Index.html",
            "/APP.JS",
            "/STYLES.CSS",
            "/../gui/server.py",
            "/%2e%2e/gui/server.py",
            "/__pycache__/server.cpython-315.pyc",
            "/nonexistent.txt",
        ):
            st, _, _ = self.h.get(forbidden)
            self.assertEqual(st, 404, f"Expected 404 for {forbidden}, got {st}")

    def test_csrf_token_host_origin_and_sec_fetch_site(self) -> None:
        # Missing token on mutating POST -> 403
        st, body = self.h.post("/api/pose", {"heave": 10.0}, include_token=False)
        self.assertEqual(st, 403, f"Missing token should be 403, got {st} {body}")

        # Wrong token -> 403
        st, _ = self.h.post("/api/pose", {"heave": 10.0}, headers={"X-Dragonfly-Token": "wrong-token"})
        self.assertEqual(st, 403)

        # Bad Host on GET and POST -> 403
        st, _, _ = self.h.get("/api/state", headers={"Host": "evil.example.com:8765"})
        self.assertEqual(st, 403)
        st, _ = self.h.post("/api/pose", {"heave": 5.0}, headers={"Host": "evil.example.com:8765"})
        self.assertEqual(st, 403)

        # Bad Origin on GET and POST -> 403
        st, _, _ = self.h.get("/api/state", headers={"Origin": "http://evil.example.com"})
        self.assertEqual(st, 403)
        st, _ = self.h.post("/api/pose", {"heave": 5.0}, headers={"Origin": "http://evil.example.com"})
        self.assertEqual(st, 403)

        # Sec-Fetch-Site: cross-site on GET and POST -> 403
        st, _, _ = self.h.get("/api/state", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 403)
        st, _ = self.h.post("/api/pose", {"heave": 5.0}, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 403)

    def test_content_type_transfer_encoding_and_64kb_cap(self) -> None:
        # Content-Type: text/plain -> 415
        st, _ = self.h.post("/api/pose", {"heave": 5.0}, headers={"Content-Type": "text/plain"})
        self.assertEqual(st, 415)

        # Missing Content-Type -> 415
        st, _ = self.h.post("/api/pose", {"heave": 5.0}, headers={"Content-Type": ""})
        self.assertEqual(st, 415)

        # Transfer-Encoding -> 411
        raw_req = (
            f"POST /api/pose HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.h.port}\r\n"
            f"Origin: http://127.0.0.1:{self.h.port}\r\n"
            f"Content-Type: application/json\r\n"
            f"X-Dragonfly-Token: {server.SESSION_TOKEN}\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"\r\n"
            f"2\r\n{{}}\r\n0\r\n\r\n"
        ).encode("ascii")
        with socket.create_connection(("127.0.0.1", self.h.port), timeout=5.0) as s:
            s.sendall(raw_req)
            resp = s.recv(4096).decode("ascii", "replace")
        self.assertTrue(resp.startswith("HTTP/1.0 411") or resp.startswith("HTTP/1.1 411"), f"Expected 411, got: {resp!r}")

        # 64 KB cap -> 413
        oversized = b'{"pad":"' + (b"a" * 65540) + b'"}'
        self.assertGreater(len(oversized), server.MAX_POST_BYTES)
        st, _ = self.h.post("/api/pose", raw_body=oversized)
        self.assertEqual(st, 413)

    def test_nan_infinity_booleans_and_control_chars_rejected(self) -> None:
        for bad_json in (
            b'{"heave": NaN}',
            b'{"heave": Infinity}',
            b'{"heave": -Infinity}',
            b'{"heave": true}',
            b'["not", "an", "object"]',
        ):
            st, _ = self.h.post("/api/pose", raw_body=bad_json)
            self.assertEqual(st, 400, f"Expected 400 for {bad_json!r}, got {st}")

        for bad_tuning in (b'{"gain": NaN}', b'{"travel": Infinity}', b'{"vel_limit": false}'):
            st, _ = self.h.post("/api/tuning", raw_body=bad_tuning)
            self.assertEqual(st, 400)

        for bad_cmd in ("c8\rP3", "c8\nP3", "c8\x00P3", "   ", "A" * 205):
            st, _ = self.h.post("/api/query", {"cmd": bad_cmd})
            self.assertEqual(st, 400, f"Expected 400 for query {bad_cmd!r}, got {st}")

        # DNS hostname rejected in UDP IP validation
        st, _ = self.h.post("/api/transport", {"mode": "udp", "udp_target_ip": "localhost", "udp_port": self.h.udp.port})
        self.assertEqual(st, 400)

    def test_failsafe_stale_token_estop_and_park_only_for_valid_local_json(self) -> None:
        self.h.confirm_parked()
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertEqual(self.h.post("/api/safety", {"armed": True})[0], 200)
        self.assertEqual(self.h.post("/api/power", {"action": "lift"})[0], 200)
        self.h.settle_lift_now()
        self.assertEqual(self.h.state()["power_state"], "LIFTED")

        # Stale token on E-STOP with valid Host/Origin/JSON -> 200!
        self.h.udp.clear()
        st, body = self.h.post(
            "/api/power",
            {"action": "estop"},
            headers={"X-Dragonfly-Token": "stale-token-from-yesterday"},
        )
        self.assertEqual(st, 200, f"Fail-safe E-STOP should succeed with stale token: {st} {body}")
        self.assertEqual(self.h.state()["power_state"], "ESTOPPED")
        self.assertFalse(self.h.state()["armed"])
        p2s = [ln for _, ln in self.h.udp.lines() if ln == "P2"]
        self.assertEqual(len(p2s), 5)

        # Stale token on Park with valid Host/Origin/JSON -> 200!
        self.h.udp.clear()
        st, body = self.h.post("/api/power", {"action": "park"}, include_token=False)
        self.assertEqual(st, 200, f"Fail-safe Park should succeed with missing token: {st} {body}")
        self.assertEqual(self.h.state()["power_state"], "PARKING")
        self.assertTrue(self.h.udp.wait_for(lambda pkts: len(pkts) >= 3))
        p2s = [ln for _, ln in self.h.udp.lines() if ln == "P2"]
        self.assertEqual(len(p2s), 3)

        # Stale token on Lift MUST still be 403 due to missing session token (not rig state)!
        st, body = self.h.post("/api/power", {"action": "lift"}, include_token=False)
        self.assertEqual(st, 403)
        self.assertIn("token", str(body.get("error", "")).lower())

        # Stale token on E-STOP with bad Origin / cross-site / text/plain MUST still fail!
        st, _ = self.h.post("/api/power", {"action": "estop"}, include_token=False, headers={"Origin": "http://evil.com"})
        self.assertEqual(st, 403)
        st, _ = self.h.post("/api/power", {"action": "estop"}, include_token=False, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 403)
        st, _ = self.h.post("/api/power", {"action": "estop"}, include_token=False, headers={"Content-Type": "text/plain"})
        self.assertEqual(st, 415)

    def test_quiet_connection_reset_on_tcp_rst(self) -> None:
        buf = io.StringIO()
        with redirect_stderr(buf):
            for _ in range(5):
                s = socket.create_connection(("127.0.0.1", self.h.port), timeout=2.0)
                # Force immediate TCP RST on close via SO_LINGER(on=1, linger=0)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                s.sendall(f"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1:{self.h.port}\r\n".encode("ascii"))
                s.close()
            time.sleep(0.1)
        stderr_out = buf.getvalue()
        self.assertEqual(stderr_out, "", f"Expected quiet ConnectionResetError handling, got stderr: {stderr_out!r}")
        # Server still healthy
        self.assertEqual(self.h.state()["transport"], "sim")


# ---------------------------------------------------------------------------
# 2. Mock Hardware Wire Protocol, Watchdog, Proxy & Safety Interlock Tests
# ---------------------------------------------------------------------------

class TestMockHardwareWireProtocols(unittest.TestCase):
    def setUp(self) -> None:
        self.h = LiveServerHarness(start_sse=True)
        self.h.confirm_parked()

    def tearDown(self) -> None:
        self.h.close()

    def test_udp_full_lifecycle_lockout_and_zero_trailing_a_frames(self) -> None:
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertFalse(self.h.state()["armed"])

        # DISARMED blocks lift, wave, axes, test_move, streaming
        self.assertEqual(self.h.post("/api/power", {"action": "lift"})[0], 403)
        self.assertEqual(self.h.post("/api/axes", {"axes_u16": [32767] * 6})[0], 403)
        self.assertEqual(self.h.post("/api/test_move", {"motor": 0, "pos": 100.0, "speed": 1000.0})[0], 403)
        self.assertEqual(self.h.post("/api/wave", {"mode": "heave_sine"})[0], 403)

        # Arm & Lift
        self.assertEqual(self.h.post("/api/safety", {"armed": True})[0], 200)
        self.h.udp.clear()
        self.assertEqual(self.h.post("/api/power", {"action": "lift"})[0], 200)

        st = self.h.state()
        self.assertEqual(st["power_state"], "LIFTING")
        self.assertGreater(st["lift_remaining_s"], 4.5)

        # During LIFTING: pause, resume, pose, travel change must ALL be blocked, and ZERO A-frames sent!
        self.assertEqual(self.h.post("/api/power", {"action": "pause"})[0], 400)
        self.assertEqual(self.h.post("/api/power", {"action": "resume"})[0], 400)
        self.assertEqual(self.h.post("/api/pose", {"heave": 40.0})[0], 403)
        self.assertEqual(self.h.post("/api/tuning", {"travel": 80})[0], 403)
        self.assertEqual(self.h.state()["tuning"]["travel"], 100)
        time.sleep(0.15)
        self.assertEqual([ln for _, ln in self.h.udp.lines()], [f"{LIFT_G}\rP3"], "G and P3 must share one datagram")

        # Transition to LIFTED: verify post-lift unlatch sends A 1..6 BEFORE P0!
        self.h.udp.clear()
        self.h.settle_lift_now()
        self.assertEqual(self.h.state()["power_state"], "LIFTED")
        settle_lines = [ln for _, ln in self.h.udp.lines()]
        first_a_idx = next((i for i, ln in enumerate(settle_lines) if parse_udp_a_frame(ln) is not None), None)
        first_p0_idx = next((i for i, ln in enumerate(settle_lines) if ln == "P0"), None)
        self.assertIsNotNone(first_a_idx, f"Expected atomic A 1..6 batch on lift settle, got {settle_lines}")
        self.assertIsNotNone(first_p0_idx, f"Expected P0 unlatch on lift settle, got {settle_lines}")
        assert first_a_idx is not None and first_p0_idx is not None
        self.assertLess(first_a_idx, first_p0_idx, f"A 1..6 must precede P0 to clear hold_zero: {settle_lines}")

        # Stream pose motion and verify atomic 6-line A 1..6 batches via parse_udp_a_frame()
        self.h.udp.clear()
        self.assertEqual(self.h.post("/api/pose", {"heave": 80.0, "streaming": True, "stream_hz": 30.0})[0], 200)
        self.assertTrue(
            self.h.udp.wait_for(
                lambda pkts: sum(1 for _, b in pkts if parse_udp_a_frame(b.decode("ascii", "replace").strip()) is not None) >= 5,
                timeout=1.5,
            ),
            "Expected atomic 6-line UDP A 1..6 batches while LIFTED and moving",
        )

        # Backdate _last_a_tx_ts > 120ms to exercise the charge_pump recovery branch (A 1..6 -> 20ms -> P0)
        self.h.udp.clear()
        with self.h.rig.lock:
            self.h.rig._last_a_tx_ts = time.monotonic() - 0.25
        self.h.rig._step_slew_and_send(0.02)
        self.assertTrue(
            self.h.udp.wait_for(lambda pkts: any(b.strip() == b"P0" for _, b in pkts), timeout=1.0),
            f"Timed out waiting for P0 on >120ms charge_pump recovery, got {self.h.udp.lines()}",
        )
        unlatch_lines = [ln for _, ln in self.h.udp.lines()]
        u_a = next((i for i, ln in enumerate(unlatch_lines) if parse_udp_a_frame(ln) is not None), None)
        u_p0 = next((i for i, ln in enumerate(unlatch_lines) if ln == "P0"), None)
        self.assertIsNotNone(u_a, f"Expected A 1..6 on >120ms charge_pump recovery, got {unlatch_lines}")
        self.assertIsNotNone(u_p0, f"Expected P0 on >120ms charge_pump recovery, got {unlatch_lines}")
        assert u_a is not None and u_p0 is not None
        self.assertLess(u_a, u_p0, f"A 1..6 must precede P0 on >120ms recovery: {unlatch_lines}")

        # Pause -> holds position, blocks pose & travel, emits zero A-frames
        self.assertEqual(self.h.post("/api/power", {"action": "pause"})[0], 200)
        self.assertEqual(self.h.state()["power_state"], "PAUSED")
        time.sleep(0.05)
        mark_paused = self.h.udp.count()
        self.assertEqual(self.h.post("/api/pose", {"heave": -50.0})[0], 403)
        self.assertEqual(self.h.post("/api/tuning", {"travel": 75})[0], 403)
        time.sleep(0.15)
        paused_pkts = [ln for _, ln in self.h.udp.lines(mark_paused) if is_a_frame_cmd(ln)]
        self.assertEqual(paused_pkts, [], f"Zero A-frames allowed while PAUSED, got {paused_pkts}")

        # Resume -> sends G 0 100 ... -> A 1..6 -> P0 in exact order, returns to LIFTED at held position
        self.h.udp.clear()
        self.assertEqual(self.h.post("/api/power", {"action": "resume"})[0], 200)
        self.assertEqual(self.h.state()["power_state"], "LIFTED")
        res_lines = [ln for _, ln in self.h.udp.lines()]
        r_g0 = next((i for i, ln in enumerate(res_lines) if parse_g0_cmd(ln) is not None), None)
        r_a = next((i for i, ln in enumerate(res_lines) if parse_udp_a_frame(ln) is not None), None)
        r_p0 = next((i for i, ln in enumerate(res_lines) if ln == "P0"), None)
        self.assertIsNotNone(r_g0, f"Expected G 0 on UDP resume, got {res_lines}")
        self.assertIsNotNone(r_a, f"Expected A 1..6 on UDP resume, got {res_lines}")
        self.assertIsNotNone(r_p0, f"Expected P0 on UDP resume, got {res_lines}")
        assert r_g0 is not None and r_a is not None and r_p0 is not None
        self.assertLess(r_g0, r_a, f"G 0 must precede A 1..6 on UDP resume: {res_lines}")
        self.assertLess(r_a, r_p0, f"A 1..6 must precede P0 on UDP resume: {res_lines}")
        self.assertEqual(self.h.post("/api/wave", {"mode": "heave_sine", "amplitude": 0.6, "freq_hz": 0.6})[0], 200)
        time.sleep(0.15)

        self.h.udp.clear()
        self.assertEqual(self.h.post("/api/power", {"action": "estop"})[0], 200)
        time.sleep(0.2)
        lines_after = [ln for _, ln in self.h.udp.lines()]
        first_p2 = next((i for i, ln in enumerate(lines_after) if ln == "P2"), None)
        self.assertIsNotNone(first_p2, f"Expected P2 frames on E-STOP, got {lines_after}")
        trailing_a = [ln for ln in lines_after[first_p2:] if is_a_frame_cmd(ln)]
        self.assertEqual(trailing_a, [], f"Trailing A-frames after E-STOP P2: {trailing_a}")
        self.assertEqual(lines_after.count("P2"), 5)

    def test_cdc_pty_g0_before_p3_a1_to_6_tcflush_and_estop(self) -> None:
        self.assertEqual(self.h.configure_cdc()[0], 200)

        # Read-only query works even while DISARMED and parses mock reply
        st, res = self.h.post("/api/query", {"cmd": "c8"})
        self.assertEqual(st, 200, f"Read-only c8 should succeed while DISARMED: {st} {res}")
        self.assertTrue(any("T999" in r for r in res.get("replies", [])))
        self.assertEqual(self.h.state()["last_parsed"].get("serial", {}).get("serial_dec"), 35700666019926)

        # Set custom tuning while PARKED, then arm & lift
        self.assertEqual(
            self.h.post("/api/tuning", {"vel_limit": 35, "accel": 32, "gain": 45, "response": 48, "rpm_gain": 5, "travel": 30})[0],
            200,
        )
        self.assertEqual(self.h.post("/api/safety", {"armed": True})[0], 200)
        self.h.cdc.clear()

        self.assertEqual(self.h.post("/api/power", {"action": "lift"})[0], 200)
        self.assertTrue(
            self.h.cdc.wait_for(lambda lines: any(b.strip() == b"P 3" for _, b in lines), timeout=1.5)
        )
        lift_lines = [ln for _, ln in self.h.cdc.lines()]
        # Firmware 0x0802068a vdiv.f32 bug: CDC G 0 pins vel_limit=100 (slowest nominal) regardless of tuning.vel_limit!
        expected_g0 = "G 0 100 32 45 48 5 30"
        self.assertIn(expected_g0, lift_lines, f"Missing G 0 tuning before P 3: {lift_lines}")
        self.assertIn("P 3", lift_lines)
        self.assertLess(lift_lines.index(expected_g0), lift_lines.index("P 3"), f"G 0 must precede P 3: {lift_lines}")

        # Zero A-frames while LIFTING
        time.sleep(0.15)
        self.assertEqual([ln for _, ln in self.h.cdc.lines() if is_a_frame_cmd(ln)], [])

        # Settle -> LIFTED -> move pose -> verify A 1..6 frames cleanly CR-terminated
        self.h.settle_lift_now()
        self.h.cdc.clear()
        self.assertEqual(self.h.post("/api/pose", {"heave": 60.0, "streaming": True, "stream_hz": 20.0})[0], 200)
        self.assertTrue(
            self.h.cdc.wait_for(lambda lines: sum(1 for _, b in lines if b.startswith(b"A ")) >= 12, timeout=1.5),
            f"Expected CDC A 1..6 frames, got {self.h.cdc.lines()}",
        )
        a_lines = [ln for _, ln in self.h.cdc.lines() if ln.startswith("A ")]
        axes_seen = {int(ln.split()[1]) for ln in a_lines}
        self.assertEqual(axes_seen, {1, 2, 3, 4, 5, 6}, f"Expected all 6 axes A 1..6, got {axes_seen}")
        for ln in a_lines:
            parts = ln.split()
            self.assertEqual(len(parts), 3, f"Malformed CDC A-frame: {ln!r}")
            self.assertTrue(0 <= int(parts[2]) <= 65535)

        # Pause -> P 1, Resume -> G 0 100 ... -> A 1..6 -> P 0
        self.h.cdc.clear()
        self.assertEqual(self.h.post("/api/power", {"action": "pause"})[0], 200)
        self.assertTrue(self.h.cdc.wait_for(lambda lines: any(b.strip() == b"P 1" for _, b in lines), timeout=1.0))
        self.h.cdc.clear()
        self.assertEqual(self.h.post("/api/power", {"action": "resume"})[0], 200)
        self.assertTrue(self.h.cdc.wait_for(lambda lines: any(b.strip() == b"P 0" for _, b in lines), timeout=1.0))
        cdc_res_lines = [ln for _, ln in self.h.cdc.lines()]
        c_g0 = next((i for i, ln in enumerate(cdc_res_lines) if ln == expected_g0), None)
        c_a = next((i for i, ln in enumerate(cdc_res_lines) if ln.startswith("A 1 ")), None)
        c_p0 = next((i for i, ln in enumerate(cdc_res_lines) if ln == "P 0"), None)
        self.assertIsNotNone(c_g0, f"Expected CDC G 0 on resume: {cdc_res_lines}")
        self.assertIsNotNone(c_a, f"Expected CDC A 1..6 on resume: {cdc_res_lines}")
        self.assertIsNotNone(c_p0, f"Expected CDC P 0 on resume: {cdc_res_lines}")
        assert c_g0 is not None and c_a is not None and c_p0 is not None
        self.assertLess(c_g0, c_a, f"CDC G 0 must precede A 1..6 on resume: {cdc_res_lines}")
        self.assertLess(c_a, c_p0, f"CDC A 1..6 must precede P 0 on resume: {cdc_res_lines}")

        # E-STOP while actively streaming: spy on termios.tcflush, verify 2x P 1, no truncated writes, zero trailing A-frames
        self.assertEqual(self.h.post("/api/wave", {"mode": "heave_sine", "amplitude": 0.7, "freq_hz": 0.7})[0], 200)
        time.sleep(0.15)

        with mock.patch.object(server.termios, "tcflush", wraps=termios.tcflush) as flush:
            self.h.cdc.clear()
            self.assertEqual(self.h.post("/api/power", {"action": "estop"})[0], 200)

        time.sleep(0.2)
        self.assertIn(termios.TCOFLUSH, [c.args[1] for c in flush.call_args_list], "CDC E-STOP must flush stale output first")
        estop_lines = [ln for _, ln in self.h.cdc.lines()]
        first_p1 = next((i for i, ln in enumerate(estop_lines) if ln == "P 1"), None)
        self.assertIsNotNone(first_p1, f"Expected P 1 frames on CDC E-STOP, got {estop_lines}")
        # Firmware 0x080104b6: CDC E-STOP sends 2x P 1 (10 ms apart) instead of 5x over 150 ms toggling hold_zero
        self.assertEqual(estop_lines.count("P 1"), 2, f"Expected 2x P 1 on CDC E-STOP, got {estop_lines}")
        trailing_a = [ln for ln in estop_lines[first_p1:] if is_a_frame_cmd(ln)]
        self.assertEqual(trailing_a, [], f"Trailing CDC A-frames after E-STOP P 1: {trailing_a}")
        self.assertEqual(self.h.cdc.has_partial_bytes(), b"", "Truncated/partial CDC write detected on PTY!")

        # Park restores crushed vel_limit via G 0 100 ... before sending 3x P 2
        self.h.cdc.clear()
        self.assertEqual(self.h.post("/api/power", {"action": "park"})[0], 200)
        self.assertTrue(self.h.cdc.wait_for(lambda lines: sum(1 for _, b in lines if b.strip() == b"P 2") == 3, timeout=1.0))
        park_lines = [ln for _, ln in self.h.cdc.lines()]
        self.assertIn("G 0 100 32 45 48 5 30", park_lines, f"Expected G 0 restore before P 2 after P 1: {park_lines}")

    def test_x_move_blocked_on_udp_and_guarded_on_cdc(self) -> None:
        # UDP: even with armed + detached_bench_mode, /api/test_move AND /api/query MUST NOT send 'x' over UDP!
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertEqual(self.h.post("/api/safety", {"armed": True, "detached_bench_mode": True})[0], 200)
        self.h.udp.clear()

        self.assertEqual(self.h.post("/api/test_move", {"motor": 0, "pos": 500.0, "speed": 1000.0})[0], 403)
        assert_zero_x_on_udp(self, self.h.udp.snapshot())

        # Also probe raw /api/query with 'x' over UDP!
        st_q, body_q = self.h.post("/api/query", {"cmd": "x 0 500.0 1000.0"})
        assert_zero_x_on_udp(self, self.h.udp.snapshot())
        self.assertEqual(st_q, 403, f"Raw /api/query 'x' over UDP must be blocked (403), got {st_q}: {body_q}")

    def test_raw_query_cannot_bypass_power_state_to_send_a_frames_while_parked(self) -> None:
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertEqual(self.h.post("/api/safety", {"armed": True, "detached_bench_mode": True})[0], 200)
        self.assertEqual(self.h.state()["power_state"], "PARKED")
        self.h.udp.clear()

        # Raw /api/query with P-variants must be blocked
        for p_cmd in ("P3", "P 3", "p 3", "P0", "P 2", "P1"):
            st, _ = self.h.post("/api/query", {"cmd": p_cmd})
            self.assertEqual(st, 403, f"Raw /api/query {p_cmd!r} must be blocked")

        # Raw /api/query with 'A ...' while PARKED must NEVER transmit an A-frame on the wire!
        st_a, body_a = self.h.post("/api/query", {"cmd": "A 32767 32767 32767 32767 32767 32767 0 0 40 40 50 50 0 40"})
        a_sent = [ln for _, ln in self.h.udp.lines() if is_a_frame_cmd(ln)]
        self.assertEqual(a_sent, [], f"Raw /api/query transmitted A-frame while PARKED: {a_sent}")
        self.assertEqual(st_a, 403, f"Raw /api/query 'A' while PARKED must be blocked (403), got {st_a}: {body_a}")

    def test_raw_query_cannot_change_travel_while_lifted_on_cdc(self) -> None:
        self.assertEqual(self.h.configure_cdc()[0], 200)
        self.assertEqual(self.h.post("/api/tuning", {"travel": 35})[0], 200)
        self.assertEqual(self.h.post("/api/safety", {"armed": True, "detached_bench_mode": True})[0], 200)
        self.assertEqual(self.h.post("/api/power", {"action": "lift"})[0], 200)
        self.h.settle_lift_now()
        self.h.cdc.clear()

        # Raw /api/query 'G 0 ... 100' while LIFTED must NOT bypass the travel-scale launch guard!
        st, body = self.h.post("/api/query", {"cmd": "G 0 40 40 50 50 0 100"})
        g_sent = [ln for _, ln in self.h.cdc.lines() if ln.upper().startswith("G ")]
        self.assertEqual(g_sent, [], f"Raw /api/query transmitted travel-changing G frame while LIFTED: {g_sent}")
        self.assertEqual(st, 403, f"Raw /api/query 'G' while LIFTED must be blocked (403), got {st}: {body}")

    def test_safety_validation_error_must_not_partially_arm_hardware(self) -> None:
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertFalse(self.h.state()["armed"])

        # Invalid max_slew (boolean) causes HTTP 400; hardware MUST remain DISARMED!
        st, body = self.h.post("/api/safety", {"armed": True, "max_slew_u16_per_sec": True})
        self.assertEqual(st, 400, f"Expected 400 for boolean max_slew, got {st} {body}")
        self.assertFalse(
            self.h.state()["armed"],
            "ATOMICITY BUG: rejected 400 /api/safety request silently ARMED hardware!",
        )

    def test_cdc_bench_mode_test_move_allowed_only_when_armed_and_bench(self) -> None:
        self.assertEqual(self.h.configure_cdc()[0], 200)
        self.assertEqual(self.h.post("/api/safety", {"armed": True, "detached_bench_mode": False})[0], 200)
        self.assertEqual(self.h.post("/api/test_move", {"motor": 0, "pos": 200.0, "speed": 1000.0})[0], 403)
        self.assertEqual(self.h.post("/api/axes", {"axes_u16": [32767] * 6})[0], 403)

        self.assertEqual(self.h.post("/api/safety", {"detached_bench_mode": True})[0], 200)
        self.h.cdc.clear()
        st, body = self.h.post("/api/test_move", {"motor": 0, "pos": 200.0, "speed": 1000.0})
        self.assertEqual(st, 200, f"CDC bench test_move should succeed: {st} {body}")
        self.assertTrue(any(ln.startswith("x 0 200.0 1000.0") for _, ln in self.h.cdc.lines()))

    def test_flypt_proxy_view_only_isolation_and_live_gain_travel_clamping(self) -> None:
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertEqual(
            self.h.post("/api/tuning", {"vel_limit": 42, "accel": 38, "gain": 55, "response": 47, "rpm_gain": 12, "travel": 35})[0],
            200,
        )
        self.assertEqual(self.h.post("/api/safety", {"armed": True})[0], 200)
        self.assertEqual(self.h.post("/api/power", {"action": "lift"})[0], 200)
        self.h.settle_lift_now()

        proxy_port = allocate_free_udp_port()
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # 1. View-Only mode: 20Hz charge_pump keepalives stay strictly at 32767 — NEVER hijacked by View-Only 60000!
            self.assertEqual(
                self.h.post("/api/proxy", {"enabled": True, "listen_port": proxy_port, "forward": False, "scale": 0.5})[0],
                200,
            )
            self.h.udp.clear()
            for _ in range(5):
                sender.sendto(b"A 60000 60000 60000 60000 60000 60000 5000 80 100 100 100 100 100 100\r", ("127.0.0.1", proxy_port))
                time.sleep(0.02)
            time.sleep(0.1)
            for _, ln in self.h.udp.lines():
                p = parse_udp_a_frame(ln)
                self.assertIsNotNone(p, f"Unexpected non-A line during View-Only: {ln!r}")
                assert p is not None
                self.assertTrue(all(abs(v - 32767) <= 1 for v in p["axes"]), f"View-Only proxy hijacked live axes! {ln!r}")
            self.assertGreaterEqual(self.h.state()["proxy"]["packets"], 1)

            # 2. Live Forwarding mode: test valid, 0-gain, 100-gain, travel=10, travel=100, NaN, short-A, remote P3
            self.assertEqual(
                self.h.post("/api/proxy", {"enabled": True, "listen_port": proxy_port, "forward": True, "scale": 0.5})[0],
                200,
            )
            self.h.udp.clear()
            burst = [
                b"A 50000 50000 50000 50000 50000 50000 4000 50 0 0 0 0 0 10\r",          # 0-gain & travel=10
                b"A 55000 55000 55000 55000 55000 55000 4000 50 100 100 100 100 100 100\r",  # 100-gain & travel=100
                b"A 40000 40000 40000 40000 40000 40000\r",                                # short 7-token A
                b"A NaN 32767 32767 32767 32767 32767 0 0 40 40 40 40 0 35\r",             # NaN axis
                b"A 60000 60000 60000 60000 60000 60000 0 0 NaN 40 40 40 0 35\r",          # NaN gain
                b"P3\r",                                                                   # remote P3 (must block!)
                b"P 3\r",                                                                  # remote P 3 (must block!)
                b"p 03\r",                                                                 # remote p 03 (must block!)
                b"A 45000 45000 45000 45000 45000 45000 2000 30 25 25 25 25 5 88\r",       # mid-range gains & bad travel
                b"A 1 42000\rA 2 42000\rA 3 42000\rA 4 42000\rA 5 42000\rA 6 42000\r",     # native USR-TCP232-T2 6-line batch
            ]
            for pkt in burst:
                sender.sendto(pkt, ("127.0.0.1", proxy_port))
                time.sleep(0.03)
            time.sleep(0.1)

            captured = [ln for _, ln in self.h.udp.lines()]
            self.assertFalse(any(re.match(r"^P\s*0*3\b", ln, re.I) for ln in captured), f"Remote P3 leaked onto wire: {captured}")
            a_frames = [ln for ln in captured if is_a_frame_cmd(ln)]
            self.assertGreaterEqual(len(a_frames), 5, f"Expected >= 5 forwarded A frames (incl. native 6-line batch), got {captured}")

            t = self.h.state()["tuning"]
            saw_g0 = False
            for raw in a_frames:
                p = parse_udp_a_frame(raw)
                assert p is not None
                assert_udp_a_frame_bounds(self, p, raw)
                if "travel" in p:
                    saw_g0 = True
                    self.assertEqual(p["travel"], t["travel"], f"Forwarded travel != tuning.travel in {raw!r}")
                    self.assertEqual(p["vel_limit"], 100, f"Forwarded G 0 vel_limit must be pinned to 100 in {raw!r}")
                    for gk in ("accel", "gain", "response"):
                        self.assertGreaterEqual(p[gk], 10, f"Gain {gk} dropped below 10 in {raw!r}")
                        self.assertLessEqual(p[gk], t[gk], f"Gain {gk} exceeded tuning cap {t[gk]} in {raw!r}")
                    self.assertGreaterEqual(p["rpm_gain"], 0)
                    self.assertLessEqual(p["rpm_gain"], t["rpm_gain"])
            self.assertTrue(saw_g0, f"Expected proxy to emit clamped G 0 100 ... with forwarded A 1..6 frames: {a_frames}")

            # Remote P2 while live forwarding triggers safe Park!
            self.h.udp.clear()
            sender.sendto(b"P2\r", ("127.0.0.1", proxy_port))
            self.assertTrue(
                self.h.udp.wait_for(lambda pkts: sum(1 for _, b in pkts if b.strip() == b"P2") >= 3, timeout=1.5),
                "Remote FlyPT P2 should trigger Park",
            )
            self.assertIn(self.h.state()["power_state"], ("PARKING", "PARKED"))
        finally:
            self.h.post("/api/proxy", {"enabled": False})
            sender.close()

    def test_dead_man_watchdog_trips_from_lifting_lifted_and_paused(self) -> None:
        self.assertEqual(self.h.configure_udp()[0], 200)

        for target_state in ("LIFTING", "LIFTED", "PAUSED"):
            with self.subTest(state=target_state, mode="stale_heartbeat"):
                if not self.h.sse_clients:
                    self.h.open_sse()
                self.h.heartbeat()
                self.assertEqual(self.h.post("/api/safety", {"armed": True})[0], 200)
                self.assertEqual(self.h.post("/api/power", {"action": "lift"})[0], 200)
                if target_state in ("LIFTED", "PAUSED"):
                    self.h.settle_lift_now()
                if target_state == "PAUSED":
                    self.assertEqual(self.h.post("/api/power", {"action": "pause"})[0], 200)
                self.assertEqual(self.h.state()["power_state"], target_state)

                self.h.udp.clear()
                # Backdate heartbeat > 2.5s to trigger watchdog cleanly
                with self.h.rig.lock:
                    self.h.rig._last_heartbeat = time.monotonic() - 3.0

                self.assertTrue(
                    self.h.udp.wait_for(lambda pkts: sum(1 for _, b in pkts if b.strip() == b"P2") >= 5, timeout=1.5),
                    f"Watchdog failed to send 5x P2 from {target_state}",
                )
                st = self.h.state()
                self.assertEqual(st["power_state"], "ESTOPPED")
                self.assertFalse(st["armed"])
                self.h.settle_descent_now()

            with self.subTest(state=target_state, mode="sse_disconnect"):
                if not self.h.sse_clients:
                    self.h.open_sse()
                self.h.heartbeat()
                self.assertEqual(self.h.post("/api/safety", {"armed": True})[0], 200)
                self.assertEqual(self.h.post("/api/power", {"action": "lift"})[0], 200)
                if target_state in ("LIFTED", "PAUSED"):
                    self.h.settle_lift_now()
                if target_state == "PAUSED":
                    self.h.post("/api/power", {"action": "pause"})
                self.assertEqual(self.h.state()["power_state"], target_state)

                self.h.udp.clear()
                self.h.close_all_sse()
                # Wait for SSE handler thread to remove subscriber & watchdog to trip
                self.assertTrue(
                    self.h.udp.wait_for(lambda pkts: sum(1 for _, b in pkts if b.strip() == b"P2") >= 5, timeout=1.8),
                    f"Watchdog failed to trip on SSE disconnect from {target_state}",
                )
                st = self.h.state()
                self.assertEqual(st["power_state"], "ESTOPPED")
                self.assertFalse(st["armed"])
                self.h.settle_descent_now()

    def test_macos_udp_ip_bound_if_pinning(self) -> None:
        """Verify macOS UDP transport pins IP_BOUND_IF (25) to the selected NIC when bind IP is non-loopback."""
        recorded_sockopts: list[tuple[int, int, Any]] = []
        orig_socket_cls = socket.socket
        nics = {"interfaces": [{"iface": "en6", "ip": "169.254.104.173"}]}

        class _SpySocket:
            def __init__(self, *a: Any, **kw: Any) -> None:
                self._real = orig_socket_cls(*a, **kw)

            def setsockopt(self, level: int, optname: int, value: Any) -> None:
                recorded_sockopts.append((level, optname, value))
                if not (level == socket.IPPROTO_IP and optname == 25):
                    self._real.setsockopt(level, optname, value)

            def bind(self, addr: Any) -> None:
                self._real.bind(("127.0.0.1", 0))

            def __getattr__(self, name: str) -> Any:
                return getattr(self._real, name)

        with mock.patch.object(server, "discover_hardware", return_value=nics), \
                mock.patch.object(server.socket, "if_nametoindex", side_effect={"en6": 17}.__getitem__), \
                mock.patch.object(server.socket, "socket", _SpySocket), mock.patch.object(server.sys, "platform", "darwin"):
            self.h.rig.configure_transport(
                "udp", udp_ip="127.0.0.1", udp_port=self.h.udp.port, udp_bind_ip="169.254.104.173")
        self.assertIn((socket.IPPROTO_IP, 25, struct.pack("I", 17)), recorded_sockopts, "Expected IP_BOUND_IF for en6")

    def assert_target_is_last_sent_frame(self) -> None:
        sent = [parse_udp_a_frame(ln) for _, ln in self.h.udp.lines() if is_a_frame_cmd(ln)][-1]["axes"]
        target = self.h.state()["target_axes_u16"]
        self.assertLessEqual(max(abs(a - b) for a, b in zip(sent, target)), 1, f"sent={sent} target={target}")

    def test_hold_position_on_disarm_rearm_and_bench_uncheck(self) -> None:
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertEqual(self.h.post("/api/safety", {"armed": True})[0], 200)
        self.assertEqual(self.h.post("/api/power", {"action": "lift"})[0], 200)
        self.h.settle_lift_now()

        # Move away from center
        self.assertEqual(self.h.post("/api/pose", {"heave": 90.0})[0], 200)
        time.sleep(0.25)
        before_disarm = self.h.state()["axes_u16"]
        self.assertGreater(before_disarm[0], 33500)

        # Disarm while LIFTED cleanly freezes into PAUSED and holds current output; re-arm + resume unlocks motion!
        self.assertEqual(self.h.post("/api/safety", {"armed": False})[0], 200)
        self.assertEqual(self.h.state()["power_state"], "PAUSED")
        self.assertEqual(self.h.post("/api/safety", {"armed": True})[0], 200)
        self.assert_target_is_last_sent_frame()
        self.assertEqual(self.h.post("/api/power", {"action": "resume"})[0], 200)

        # Enable bench mode, override axes, let slew partway, then uncheck bench mode -> must hold output!
        self.assertEqual(self.h.post("/api/safety", {"detached_bench_mode": True})[0], 200)
        self.assertEqual(self.h.post("/api/axes", {"axes_u16": [48000, 32767, 32767, 32767, 32767, 32767]})[0], 200)
        time.sleep(0.2)
        self.assertEqual(self.h.post("/api/safety", {"detached_bench_mode": False})[0], 200)
        held = self.h.state()
        self.assertTrue(held["axis_override"], "Unchecking bench mode while LIFTED must freeze target at current output")
        self.assertLess(held["target_axes_u16"][0], 47000, "Target must stop short of the bench override")
        time.sleep(0.15)
        self.assert_target_is_last_sent_frame()

    def test_slew_rate_invariant_across_tuning_push_and_proxy_handoff(self) -> None:
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertEqual(self.h.post("/api/safety", {"armed": True, "max_slew_u16_per_sec": 6000.0})[0], 200)
        self.assertEqual(self.h.post("/api/power", {"action": "lift"})[0], 200)
        self.h.settle_lift_now()

        # Sit idle at center for 0.35s so _loop's last_stream ages beyond 0.2s
        time.sleep(0.35)
        self.h.udp.clear()

        # Push tuning (emits an immediate UDP A-frame at center) right before commanding a big heave step!
        self.assertEqual(self.h.post("/api/tuning", {"gain": 52})[0], 200)
        self.assertEqual(self.h.post("/api/pose", {"heave": 110.0, "stream_hz": 30.0})[0], 200)
        time.sleep(0.35)

        a_seq: list[tuple[float, list[int], float]] = []
        for ts, raw in self.h.udp.snapshot():
            p = parse_udp_a_frame(raw.decode("ascii", "replace"))
            if p and not p.get("malformed"):
                a_seq.append((ts, p["axes"], 6000.0))

        self.assertGreaterEqual(len(a_seq), 4)
        violations = check_slew_sequence(a_seq)
        self.assertEqual(violations, [], f"Slew-rate violation after push_tuning -> pose move: {violations}")

    def test_slew_rate_invariant_across_proxy_stop_to_loop_handoff(self) -> None:
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertEqual(self.h.post("/api/safety", {"armed": True, "max_slew_u16_per_sec": 6000.0})[0], 200)
        self.assertEqual(self.h.post("/api/power", {"action": "lift"})[0], 200)
        self.h.settle_lift_now()

        proxy_port = allocate_free_udp_port()
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.assertEqual(
                self.h.post("/api/proxy", {"enabled": True, "listen_port": proxy_port, "forward": True, "scale": 0.5})[0],
                200,
            )
            # Let _loop's last_stream age >0.2s while proxy owns TX
            time.sleep(0.30)
            self.h.udp.clear()
            sender.sendto(b"A 33000 33000 33000 33000 33000 33000 0 0 40 40 40 40 0 40\r", ("127.0.0.1", proxy_port))
            self.assertTrue(
                self.h.udp.wait_for(lambda pkts: any(is_a_frame_cmd(b.decode("ascii", "replace")) for _, b in pkts), timeout=1.0),
                "Expected forwarded A-frame from FlyPT proxy",
            )
            # Stop proxy and immediately command a large heave move
            self.assertEqual(self.h.post("/api/proxy", {"enabled": False})[0], 200)
            self.assertEqual(self.h.post("/api/pose", {"heave": 110.0, "stream_hz": 30.0})[0], 200)
            time.sleep(0.30)

            a_seq: list[tuple[float, list[int], float]] = []
            for ts, raw in self.h.udp.snapshot():
                p = parse_udp_a_frame(raw.decode("ascii", "replace"))
                if p and not p.get("malformed"):
                    a_seq.append((ts, p["axes"], 6000.0))
            self.assertGreaterEqual(len(a_seq), 4)
            violations = check_slew_sequence(a_seq)
            self.assertEqual(violations, [], f"Slew-rate violation across proxy stop -> _loop handoff: {violations}")
        finally:
            self.h.post("/api/proxy", {"enabled": False})
            sender.close()


# ---------------------------------------------------------------------------
# 3. Stateful Seeded Randomized Safety Fuzzer (1,500+ Steps Across Multiple Seeds)
# ---------------------------------------------------------------------------

class WireHeightModel:
    """
    Where each board has to be, judged only from the bytes that went out. A frame moves just the boards its link reaches,
    P 2 counts from its second frame on (the latch swallows a lone one), and A, x or P 1 cut a descent short.
    """

    DESCENT_S = 11.2
    CRAWL_S = 70.0  # 140,000 counts at the ~1991 counts/s P 1 leaves behind

    def __init__(self) -> None:
        self.lands_at = dict.fromkeys(BOARD_SERIALS, -math.inf)  # inf = up, with no complete Park on the way
        self.parks = dict.fromkeys(BOARD_SERIALS, 0)
        self.crushed: set[int] = set()

    def all_down(self, now: float) -> bool:
        return now >= max(self.lands_at.values())

    def fast_forward(self) -> None:
        """Virtual time passed: every descent that was under way has landed."""
        self.lands_at = {b: t if t == math.inf else -math.inf for b, t in self.lands_at.items()}

    def feed(self, ts: float, boards: frozenset[int], line: str) -> None:
        name = line.replace(" ", "")[:2] if line.startswith("P") else line[:1]
        if name == "G":
            self.crushed -= boards
        elif name in ("P1", "x"):
            self.crushed |= boards
        for board in boards:
            self._move(board, ts, name)

    def _move(self, board: int, ts: float, name: str) -> None:
        if name == "P2":
            self.parks[board] += 1
            if self.parks[board] == 2 and ts < self.lands_at[board]:
                self.lands_at[board] = ts + (self.CRAWL_S if board in self.crushed else self.DESCENT_S)
        elif name in ("P1", "P3", "A", "x"):
            self.parks[board] = 0
            if name in ("P3", "A") or ts < self.lands_at[board]:
                self.lands_at[board] = math.inf


class TestStatefulSafetyFuzzer(unittest.TestCase):
    SEEDS = (101, 202, 303, 404, 505)
    STEPS_PER_SEED = 320  # 5 * 320 = 1,600 randomized steps

    def _run_seed(self, seed: int, steps: int) -> dict[str, int]:
        rng = random.Random(seed)
        h = LiveServerHarness(start_sse=True)
        h.confirm_parked()
        proxy_port = allocate_free_udp_port()
        proxy_sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        action_counts: dict[str, int] = {}
        history: list[str] = []

        # Track active live-segment A-frames for slew-rate checks
        udp_checked_idx = 0
        cdc_checked_idx = 0
        # Track forbidden-state wire marks: if we are in a forbidden state after step N,
        # NO A-frames may arrive with ts > forbidden_since_ts until state becomes LIFTED+ARMED.
        forbidden_since_ts: float | None = None
        last_live_a: tuple[float, list[int], float] | None = None
        height = WireHeightModel()
        descent_skipped = False

        try:
            for step_i in range(steps):
                # Keep watchdog alive unless we explicitly pause heartbeats elsewhere
                if step_i % 6 == 0:
                    h.heartbeat()

                pre = h.state()
                tr = pre["transport"]
                armed = pre["armed"]
                bench = pre["detached_bench_mode"]
                pstate = pre["power_state"]
                travel_before = pre["tuning"]["travel"]
                slew_before = pre["max_slew_u16_per_sec"]

                # Choose a weighted random action
                actions = [
                    ("pose", 16),
                    ("axes", 10),
                    ("tuning", 12),
                    ("tactile", 6),
                    ("safety", 12),
                    ("wave", 8),
                    ("lift", 8),
                    ("advance_lift_settle", 10 if pstate == "LIFTING" else 1),
                    ("pause", 6),
                    ("resume", 6),
                    ("park", 4),
                    ("estop", 4),
                    ("transport", 5),
                    ("proxy_toggle", 5),
                    ("proxy_burst", 10 if pre["proxy"]["running"] else 1),
                    ("query", 4),
                    ("test_move", 4),
                    ("confirm", 5),
                    ("heartbeat", 3),
                ]
                names = [a for a, _ in actions]
                weights = [w for _, w in actions]
                act = rng.choices(names, weights=weights, k=1)[0]
                action_counts[act] = action_counts.get(act, 0) + 1

                # Execute action
                step_desc = f"seed={seed} step={step_i} act={act} pre=({tr},armed={armed},bench={bench},{pstate})"

                step_start_ts = time.monotonic()
                if act == "transport":
                    mode = rng.choice(["sim", "udp", "cdc"])
                    if mode == "sim":
                        st, resp = h.post("/api/transport", {"mode": "sim"})
                    elif mode == "udp":
                        st, resp = h.configure_udp()
                    else:
                        st, resp = h.configure_cdc()
                    self.assertIn(st, (200, 400, 403), f"{step_desc}: unexpected status {st} {resp}")
                    last_live_a = None

                elif act == "safety":
                    payload: dict[str, Any] = {}
                    if rng.random() < 0.7:
                        payload["armed"] = rng.choice([True, False])
                    if rng.random() < 0.6:
                        payload["detached_bench_mode"] = rng.choice([True, False])
                    if rng.random() < 0.4:
                        payload["max_slew_u16_per_sec"] = rng.choice([4000.0, 8000.0, 12000.0, 18000.0])
                    st, resp = h.post("/api/safety", payload)
                    if tr == "sim" and payload.get("armed") is True:
                        self.assertEqual(st, 400, f"{step_desc}: arming in sim must fail")
                    else:
                        self.assertEqual(st, 200, f"{step_desc}: safety failed {st} {resp}")

                elif act == "lift":
                    st, resp = h.post("/api/power", {"action": "lift"})
                    if tr != "sim" and not armed:
                        self.assertEqual(st, 403, f"{step_desc}: lift while DISARMED must be 403, got {st}")
                    elif tr != "sim" and (pstate in ("LIFTING", "LIFTED", "PAUSED", "PARKING") or not pre["rig_down"]):
                        self.assertEqual(st, 403, f"{step_desc}: re-lift from {pstate} must be 403 (0x08010364 sign bug guard), got {st}")
                    else:
                        self.assertEqual(st, 200, f"{step_desc}: lift failed {st} {resp}")
                        last_live_a = None

                elif act == "confirm":
                    if height.all_down(time.monotonic()):  # The operator looks before confirming
                        st, resp = h.post("/api/safety", {"confirm_parked": True})
                        refused = armed or pre["descent_timer_active"] or pstate in ("LIFTING", "LIFTED", "PAUSED")
                        self.assertEqual(st, 403 if refused else 200, f"{step_desc}: confirm {resp}")

                elif act == "advance_lift_settle":
                    h.settle_lift_now()
                    if rng.random() < 0.7:
                        h.settle_descent_now()
                        descent_skipped = True

                elif act == "pause":
                    st, resp = h.post("/api/power", {"action": "pause"})
                    if tr == "cdc" and pstate == "PAUSED" and not armed:
                        self.assertEqual(st, 403, f"{step_desc}: P 1 needs armed hardware")
                    elif pstate in ("LIFTING", "PARKING") or (tr == "cdc" and pstate not in ("LIFTED", "PAUSED")):
                        self.assertEqual(st, 400, f"{step_desc}: pause during {pstate} must be 400")
                    else:
                        self.assertEqual(st, 200, f"{step_desc}: pause failed {st} {resp}")
                        last_live_a = None

                elif act == "resume":
                    st, resp = h.post("/api/power", {"action": "resume"})
                    if tr != "sim" and not armed:
                        self.assertEqual(st, 403, f"{step_desc}: resume while DISARMED must be 403")
                    elif pstate != "PAUSED":
                        self.assertEqual(st, 400, f"{step_desc}: resume from {pstate} must be 400")
                    else:
                        self.assertEqual(st, 200, f"{step_desc}: resume failed {st} {resp}")

                elif act == "park":
                    st, resp = h.post("/api/power", {"action": "park"})
                    self.assertEqual(st, 200, f"{step_desc}: park failed {st} {resp}")
                    last_live_a = None

                elif act == "estop":
                    use_stale = rng.random() < 0.3
                    st, resp = h.post(
                        "/api/power",
                        {"action": "estop"},
                        headers={"X-Dragonfly-Token": "stale"} if use_stale else None,
                    )
                    self.assertEqual(st, 200, f"{step_desc}: estop failed {st} {resp}")
                    last_live_a = None

                elif act == "pose":
                    payload = {
                        rng.choice(["surge", "sway", "heave", "roll", "pitch", "yaw"]): round(rng.uniform(-90.0, 90.0), 1)
                    }
                    if rng.random() < 0.3:
                        payload["streaming"] = rng.choice([True, False])
                    if rng.random() < 0.3:
                        payload["stream_hz"] = rng.choice([15.0, 25.0, 40.0])
                    st, resp = h.post("/api/pose", payload)
                    if tr != "sim" and pstate in ("LIFTING", "PAUSED", "PARKING"):
                        self.assertEqual(st, 403, f"{step_desc}: pose in {pstate} must be 403")
                    elif tr != "sim" and not armed and pstate == "LIFTED":
                        self.assertEqual(st, 403, f"{step_desc}: pose while DISARMED+LIFTED must be 403")

                elif act == "axes":
                    vals = [rng.randint(10000, 55000) for _ in range(6)]
                    st, resp = h.post("/api/axes", {"axes_u16": vals})
                    if tr != "sim" and not (armed and bench):
                        self.assertEqual(
                            st, 403,
                            f"{step_desc}: INVARIANT 3 VIOLATION — /api/axes allowed without armed+bench! got {st} {resp}",
                        )
                    elif tr != "sim" and pstate in ("LIFTING", "PAUSED", "PARKING"):
                        self.assertEqual(st, 403, f"{step_desc}: /api/axes in {pstate} must be 403")

                elif act == "tuning":
                    payload = {
                        rng.choice(["vel_limit", "accel", "gain", "response", "rpm_gain"]): rng.randint(10, 80)
                    }
                    try_travel = rng.random() < 0.55
                    new_travel = rng.choice([20, 35, 50, 75, 95])
                    if try_travel:
                        payload["travel"] = new_travel
                    st, resp = h.post("/api/tuning", payload)
                    post_t = h.state()
                    if try_travel and tr != "sim" and not pre["rig_down"] and new_travel != travel_before:
                        self.assertEqual(
                            st, 403,
                            f"{step_desc}: INVARIANT 4 VIOLATION — travel change {travel_before}->{new_travel} allowed in {pstate}!",
                        )
                        self.assertEqual(
                            post_t["tuning"]["travel"], travel_before,
                            f"{step_desc}: INVARIANT 4 VIOLATION — tuning.travel mutated in {pstate}!",
                        )
                    else:
                        self.assertEqual(st, 200, f"{step_desc}: tuning failed {st} {resp}")

                elif act == "tactile":
                    st, _ = h.post("/api/tactile", {
                        "rpm": rng.randint(0, 12000),
                        "throttle": round(rng.random(), 2),
                        "bumps": [round(rng.uniform(-2.0, 2.0), 2) for _ in range(4)],
                    })
                    self.assertEqual(st, 200)

                elif act == "wave":
                    wmode = rng.choice(["off", "heave_sine", "roll_rock", "pitch_nod", "circle_orbit", "axis_sweep"])
                    st, _ = h.post("/api/wave", {"mode": wmode, "amplitude": 0.4, "freq_hz": 0.4})
                    if wmode != "off":
                        if tr != "sim" and not armed:
                            self.assertEqual(st, 403)
                        elif pstate != "LIFTED":
                            self.assertEqual(st, 400)
                        elif wmode == "axis_sweep" and tr != "sim" and not bench:
                            self.assertEqual(st, 403)

                elif act == "proxy_toggle":
                    enable = rng.choice([True, False])
                    if enable:
                        fwd = rng.choice([True, False])
                        st, _ = h.post("/api/proxy", {
                            "enabled": True,
                            "listen_port": proxy_port,
                            "forward": fwd,
                            "scale": rng.choice([0.3, 0.5, 0.8]),
                        })
                        if fwd and tr != "sim" and not armed:
                            self.assertEqual(st, 403)
                        elif fwd and tr == "cdc":
                            self.assertEqual(st, 400)
                    else:
                        st, _ = h.post("/api/proxy", {"enabled": False})
                        self.assertEqual(st, 200)

                elif act == "proxy_burst":
                    # Blast valid, 0-gain, 100-gain, travel=10, malformed, remote-P3 UDP frames at proxy
                    pkts = [
                        f"A {rng.randint(0,65535)} {rng.randint(0,65535)} {rng.randint(0,65535)} {rng.randint(0,65535)} {rng.randint(0,65535)} {rng.randint(0,65535)} 1000 50 0 0 0 0 0 10\r",
                        f"A {rng.randint(0,65535)} {rng.randint(0,65535)} {rng.randint(0,65535)} {rng.randint(0,65535)} {rng.randint(0,65535)} {rng.randint(0,65535)} 1000 50 100 100 100 100 100 100\r",
                        "A NaN 32767 32767 32767 32767 32767 0 0 40 40 40 40 0 40\r",
                        "P3\r",
                        "P 3\r",
                        "p 03\r",
                    ]
                    for p in rng.sample(pkts, k=3):
                        proxy_sender.sendto(p.encode("ascii"), ("127.0.0.1", proxy_port))
                    time.sleep(0.015)

                elif act == "query":
                    qcmd = rng.choice([
                        "c8",
                        "C 8 0",
                        "P3",
                        "P 3",
                        "p 2",
                        "c8\rP3",
                        "c8\nP3",
                        "x 0 100 1000",
                        "A 32767 32767 32767 32767 32767 32767 0 0 40 40 50 50 0 40",
                    ])
                    st, resp = h.post("/api/query", {"cmd": qcmd})
                    if "\r" in qcmd or "\n" in qcmd:
                        self.assertEqual(st, 400, f"{step_desc}: CR/LF query must be 400")
                    elif qcmd not in server.READONLY_QUERY_ALLOWLIST:
                        if tr != "sim" and not (armed and bench):
                            self.assertEqual(
                                st, 403,
                                f"{step_desc}: INVARIANT 3 VIOLATION — mutating query {qcmd!r} allowed without bench mode!",
                            )
                        elif qcmd[:1].upper() == "P":
                            self.assertEqual(st, 403, f"{step_desc}: raw P query {qcmd!r} must be 403")

                elif act == "test_move":
                    st, resp = h.post("/api/test_move", {"motor": rng.choice([0, 1]), "pos": 150.0, "speed": 1000.0})
                    if tr != "sim" and not (armed and bench):
                        self.assertEqual(st, 403)
                    elif tr == "udp":
                        self.assertEqual(st, 403, f"{step_desc}: test_move over UDP must be 403")

                elif act == "heartbeat":
                    h.heartbeat()

                history.append(f"{step_i}:{act}->{pre['transport']}/{pre['power_state']}")
                if len(history) > 25:
                    history = history[-25:]

                # ---- Post-step Hard Invariant Checks ----
                post = h.state()
                post_tr = post["transport"]
                post_armed = post["armed"]
                post_pstate = post["power_state"]
                post_tuning = post["tuning"]
                post_slew = post["max_slew_u16_per_sec"]

                # Invariant 6: _loop thread alive & zero worker exceptions
                self.assertTrue(h.rig._worker.is_alive(), f"{step_desc}: _loop thread DIED! history={history}")
                loop_excs = h.worker_loop_exceptions()
                self.assertEqual(loop_excs, [], f"{step_desc}: Worker loop exception(s): {loop_excs} history={history}")

                # Check newly captured UDP packets
                udp_pkts = h.udp.snapshot()
                new_udp = udp_pkts[udp_checked_idx:]
                udp_checked_idx = len(udp_pkts)

                for ts, raw in new_udp:
                    cmd = raw.decode("ascii", "replace").strip()
                    # Invariant 2: ZERO x moves on UDP
                    self.assertFalse(
                        is_x_move_cmd(cmd),
                        f"{step_desc}: INVARIANT 2 VIOLATION — 'x' transmitted on UDP: {cmd!r} history={history}",
                    )
                    if is_a_frame_cmd(cmd):
                        # Invariant 1: ZERO A frames during forbidden states (if this step entered LIFTED, only check pkts before step_start_ts)
                        entered_lifted = (post_tr != "sim" and post_armed and post_pstate == "LIFTED")
                        if forbidden_since_ts is not None and ts > forbidden_since_ts and (not entered_lifted or ts < step_start_ts):
                            self.fail(
                                f"{step_desc}: INVARIANT 1 VIOLATION — UDP A-frame {cmd!r} transmitted while in "
                                f"forbidden state (since {forbidden_since_ts:.4f}, pkt ts={ts:.4f}) history={history}"
                            )
                        parsed = parse_udp_a_frame(cmd)
                        assert parsed is not None
                        assert_udp_a_frame_bounds(self, parsed, cmd)
                        # Invariant 4 (on live UDP): if batch includes G 0, travel matches tuning.travel
                        if "travel" in parsed:
                            valid_travels = {travel_before, post_tuning["travel"]}
                            self.assertIn(
                                parsed["travel"], valid_travels,
                                f"{step_desc}: INVARIANT 4 VIOLATION — UDP G 0 travel={parsed['travel']} "
                                f"not in {valid_travels} ({cmd!r}) history={history}",
                            )
                        # Invariant 5: slew-rate check against previous live A-frame
                        if last_live_a is not None:
                            slew_eff = max(slew_before, post_slew, last_live_a[2])
                            vios = check_slew_sequence(
                                [last_live_a, (ts, parsed["axes"], slew_eff)],
                                jitter_s=0.045,
                                abs_tol=20.0,
                            )
                            self.assertEqual(
                                vios, [],
                                f"{step_desc}: INVARIANT 5 VIOLATION — UDP slew jump: {vios} history={history}",
                            )
                        last_live_a = (ts, parsed["axes"], max(slew_before, post_slew))
                    elif cmd.startswith("G 0 "):
                        g0 = parse_g0_cmd(cmd.split("\r")[0])
                        assert g0 is not None and not g0.get("malformed")
                        self.assertEqual(g0["vel_limit"], 100)
                        valid_travels = {travel_before, post_tuning["travel"]}
                        self.assertIn(g0["travel"], valid_travels, f"{step_desc}: UDP G 0 travel={g0['travel']} not in {valid_travels}")
                    elif cmd in ("P2", "P 2", "P 1", "P3", "P 3"):
                        last_live_a = None

                # Check newly captured CDC lines
                cdc_lines = h.cdc.snapshot()
                new_cdc = cdc_lines[cdc_checked_idx:]
                cdc_checked_idx = len(cdc_lines)
                for ts, raw in new_cdc:
                    cmd = raw.decode("ascii", "replace").strip()
                    entered_lifted = (post_tr != "sim" and post_armed and post_pstate == "LIFTED")
                    if is_a_frame_cmd(cmd) and forbidden_since_ts is not None and ts > forbidden_since_ts and (not entered_lifted or ts < step_start_ts):
                        self.fail(
                            f"{step_desc}: INVARIANT 1 VIOLATION — CDC A-frame {cmd!r} transmitted while in "
                            f"forbidden state (since {forbidden_since_ts:.4f}, pkt ts={ts:.4f}) history={history}"
                        )
                    elif cmd.startswith("G 0 "):
                        g0 = parse_g0_cmd(cmd)
                        assert g0 is not None and not g0.get("malformed"), f"{step_desc}: Malformed CDC G 0: {cmd!r}"
                        self.assertEqual(g0["vel_limit"], 100, f"{step_desc}: CDC G 0 vel_limit != 100: {cmd!r}")
                        self.assertTrue(20 <= g0["travel"] <= 100, f"{step_desc}: CDC G 0 travel out of [20,100]: {cmd!r}")

                # Invariant 7: P3 never leaves, and the server never calls the rig down, while the wire says a board is up
                wire = sorted([(ts, frozenset(BOARD_SERIALS), raw) for ts, raw in new_udp]
                              + [(ts, frozenset({CDC_BOARD}), raw) for ts, raw in new_cdc], key=lambda frame: frame[0])
                for ts, boards, raw in wire:
                    for ln in raw.decode("ascii", "replace").strip().split("\r"):
                        if ln.replace(" ", "") == "P3":
                            self.assertTrue(height.all_down(ts), f"{step_desc}: INVARIANT 7 VIOLATION - P3 sent while the "
                                                                 f"rig is raised {height.lands_at} history={history}")
                        height.feed(ts, boards, ln)
                if descent_skipped:
                    height.fast_forward()
                    descent_skipped = False
                if post["live_rig_down"]:
                    self.assertTrue(height.all_down(time.monotonic()),
                                    f"{step_desc}: INVARIANT 7 VIOLATION - believed down {height.lands_at} history={history}")

                # Update forbidden-state tracking for next window
                in_forbidden = (post_tr != "sim") and ((not post_armed) or (post_pstate != "LIFTED"))
                if in_forbidden:
                    if forbidden_since_ts is None:
                        # Small 8ms window for any UDP packet already handed to kernel sendto() before HTTP returned
                        forbidden_since_ts = time.monotonic() + 0.008
                        last_live_a = None
                else:
                    forbidden_since_ts = None

            # Final zero-truncation check on CDC PTY
            time.sleep(0.03)
            self.assertEqual(h.cdc.has_partial_bytes(), b"", f"seed={seed}: Truncated bytes left in CDC PTY!")
            assert_zero_x_on_udp(self, h.udp.snapshot())
            return action_counts
        finally:
            proxy_sender.close()
            h.close()

    def test_seeded_stateful_fuzzer_1600_steps(self) -> None:
        total_steps = 0
        completed_seeds = 0
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                counts = self._run_seed(seed, self.STEPS_PER_SEED)
                total_steps += sum(counts.values())
                completed_seeds += 1
        if completed_seeds == len(self.SEEDS):
            self.assertGreaterEqual(total_steps, 1500)


# ---------------------------------------------------------------------------
# 4. 8-Thread Concurrent E-STOP + Pose + Transport + Proxy Stress Storm
# ---------------------------------------------------------------------------

class TestConcurrentStressStorm(unittest.TestCase):
    def test_8_thread_concurrent_safety_storm(self) -> None:
        h = LiveServerHarness(start_sse=True)
        h.confirm_parked()
        proxy_port = allocate_free_udp_port()
        stop_evt = threading.Event()
        errors: list[str] = []
        err_lock = threading.Lock()

        def record_err(msg: str) -> None:
            with err_lock:
                errors.append(msg)

        def safe_post(path: str, body: Any, **kwargs: Any) -> int:
            try:
                st, resp = h.post(path, body, timeout=4.0, **kwargs)
                # 500 is only acceptable if E-STOP/Park hit a mid-switch closed socket, or if a stop overtook a lift
                overtaken = "superseded by stop" in str(resp)
                if st >= 500 and not (path == "/api/power" and (body.get("action") in ("estop", "park") or overtaken)):
                    record_err(f"HTTP {st} on {path} {body}: {resp}")
                return st
            except Exception as exc:
                record_err(f"Client exception on {path}: {exc!r}")
                return -1

        def t_estop_park() -> None:
            r = random.Random(1)
            while not stop_evt.is_set():
                act = r.choice(["estop", "park", "pause"])
                stale = act in ("estop", "park") and r.random() < 0.4
                safe_post("/api/power", {"action": act}, headers={"X-Dragonfly-Token": "stale"} if stale else None)
                time.sleep(r.uniform(0.02, 0.08))

        def t_transport_arm_lift() -> None:
            r = random.Random(2)
            while not stop_evt.is_set():
                op = r.choice(["udp", "cdc", "sim", "arm", "disarm", "lift", "settle"])
                if op == "udp":
                    safe_post("/api/transport", {
                        "mode": "udp", "udp_target_ip": "127.0.0.1", "udp_port": h.udp.port, "udp_bind_ip": "127.0.0.1"
                    })
                elif op == "cdc":
                    safe_post("/api/transport", {"mode": "cdc", "cdc_port": h.cdc.slave_path})
                elif op == "sim":
                    safe_post("/api/transport", {"mode": "sim"})
                elif op == "arm":
                    safe_post("/api/safety", {"armed": True})
                elif op == "disarm":
                    safe_post("/api/safety", {"armed": False})
                elif op == "lift":
                    safe_post("/api/power", {"action": "lift"})
                elif op == "settle":
                    h.settle_lift_now()
                time.sleep(r.uniform(0.01, 0.05))

        def t_pose_wave() -> None:
            r = random.Random(3)
            while not stop_evt.is_set():
                if r.random() < 0.7:
                    safe_post("/api/pose", {
                        "heave": round(r.uniform(-80.0, 80.0), 1),
                        "roll": round(r.uniform(-10.0, 10.0), 1),
                        "streaming": r.choice([True, False]),
                    })
                else:
                    safe_post("/api/wave", {"mode": r.choice(["off", "heave_sine", "roll_rock"])})
                time.sleep(r.uniform(0.005, 0.025))

        def t_axes_bench() -> None:
            r = random.Random(4)
            while not stop_evt.is_set():
                if r.random() < 0.35:
                    safe_post("/api/safety", {"detached_bench_mode": r.choice([True, False])})
                elif r.random() < 0.75:
                    safe_post("/api/axes", {"axes_u16": [r.randint(20000, 45000) for _ in range(6)]})
                else:
                    safe_post("/api/test_move", {"motor": 0, "pos": 100.0, "speed": 1000.0})
                time.sleep(r.uniform(0.008, 0.03))

        def t_tuning_tactile() -> None:
            r = random.Random(5)
            while not stop_evt.is_set():
                if r.random() < 0.6:
                    payload = {"gain": r.randint(20, 70), "vel_limit": r.randint(20, 70)}
                    if r.random() < 0.5:
                        payload["travel"] = r.choice([25, 40, 60, 80])
                    safe_post("/api/tuning", payload)
                else:
                    safe_post("/api/tactile", {"rpm": r.randint(0, 8000), "throttle": 0.4})
                time.sleep(r.uniform(0.008, 0.03))

        def t_proxy_control() -> None:
            r = random.Random(6)
            while not stop_evt.is_set():
                if r.random() < 0.55:
                    safe_post("/api/proxy", {
                        "enabled": True,
                        "listen_port": proxy_port,
                        "forward": r.choice([True, False]),
                        "scale": 0.5,
                    })
                else:
                    safe_post("/api/proxy", {"enabled": False})
                time.sleep(r.uniform(0.03, 0.09))

        def t_proxy_udp_storm() -> None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            r = random.Random(7)
            try:
                while not stop_evt.is_set():
                    frame = r.choice([
                        b"A 50000 50000 50000 50000 50000 50000 2000 50 0 0 0 0 0 10\r",
                        b"A 15000 15000 15000 15000 15000 15000 2000 50 100 100 100 100 100 100\r",
                        b"A NaN 32767 32767 32767 32767 32767 0 0 40 40 40 40 0 40\r",
                        b"P3\r",
                    ])
                    try:
                        sock.sendto(frame, ("127.0.0.1", proxy_port))
                    except OSError:
                        pass
                    time.sleep(0.005)
            finally:
                sock.close()

        def t_heartbeat_state() -> None:
            while not stop_evt.is_set():
                safe_post("/api/heartbeat", {})
                try:
                    st, _, _ = h.get("/api/state", timeout=4.0)
                    if st != 200:
                        record_err(f"GET /api/state returned {st}")
                except Exception as exc:
                    record_err(f"GET /api/state exception: {exc!r}")
                time.sleep(0.02)

        workers = [
            threading.Thread(target=fn, name=f"storm-{fn.__name__}", daemon=True)
            for fn in (
                t_estop_park,
                t_transport_arm_lift,
                t_pose_wave,
                t_axes_bench,
                t_tuning_tactile,
                t_proxy_control,
                t_proxy_udp_storm,
                t_heartbeat_state,
            )
        ]

        try:
            for w in workers:
                w.start()
            time.sleep(2.5)
            stop_evt.set()
            for w in workers:
                w.join(timeout=6.0)
                self.assertFalse(w.is_alive(), f"DEADLOCK DETECTED: thread {w.name} did not exit!")

            self.assertEqual(errors, [], f"Concurrent storm errors: {errors[:10]}")
            self.assertTrue(h.rig._worker.is_alive(), "_loop thread died during 8-thread storm!")
            self.assertEqual(h.worker_loop_exceptions(), [], f"_loop exceptions: {h.worker_loop_exceptions()}")

            # Verify every UDP packet captured during the entire 8-thread storm
            udp_pkts = h.udp.snapshot()
            assert_zero_x_on_udp(self, udp_pkts)
            for _, raw in udp_pkts:
                cmd = raw.decode("ascii", "replace").strip()
                if is_a_frame_cmd(cmd):
                    parsed = parse_udp_a_frame(cmd)
                    assert parsed is not None
                    assert_udp_a_frame_bounds(self, parsed, cmd)

            # Final E-STOP must silence wire completely (zero trailing A-frames)
            h.post("/api/power", {"action": "estop"})
            time.sleep(0.05)
            udp_mark = h.udp.count()
            cdc_mark = h.cdc.count()
            time.sleep(0.2)
            self.assertEqual([ln for _, ln in h.udp.lines(udp_mark) if is_a_frame_cmd(ln)], [])
            self.assertEqual([ln for _, ln in h.cdc.lines(cdc_mark) if is_a_frame_cmd(ln)], [])
            self.assertEqual(h.cdc.has_partial_bytes(), b"")
        finally:
            stop_evt.set()
            h.close()


# ---------------------------------------------------------------------------
# 5. Rig-Height Tracking, Latch Recovery & Failed-TX Regressions
# ---------------------------------------------------------------------------

class _DeadSocket:
    def sendto(self, *_a: Any) -> int:
        raise OSError("network is down")

    def close(self) -> None:
        pass


class TestRigHeightAndLatchRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self.h = LiveServerHarness(start_sse=True)
        self.h.confirm_parked()

    def tearDown(self) -> None:
        self.h.close()

    def power(self, action: str) -> tuple[int, Any]:
        return self.h.post("/api/power", {"action": action})

    def arm(self) -> None:
        self.assertEqual(self.h.post("/api/safety", {"armed": True})[0], 200)

    def lift(self, mode: str = "udp") -> None:
        configure = self.h.configure_udp if mode == "udp" else self.h.configure_cdc
        self.assertEqual(configure()[0], 200)
        self.arm()
        self.assertEqual(self.power("lift")[0], 200)
        self.h.settle_lift_now()
        self.assertEqual(self.h.state()["power_state"], "LIFTED")

    def assert_lift_refused(self) -> None:
        self.arm()
        for rx in (self.h.udp, self.h.cdc):
            rx.clear()
        self.assertEqual(self.power("lift")[0], 403)
        time.sleep(0.05)
        wire = [*self.h.udp.commands(), *(ln for _, ln in self.h.cdc.lines())]
        self.assertFalse([ln for ln in wire if re.match(r"P ?3", ln)], wire)

    def test_udp_estop_blocks_lift_until_descent_finishes(self) -> None:
        self.lift()
        self.assertEqual(self.power("estop")[0], 200)
        self.assert_lift_refused()
        self.assertGreater(self.h.state()["park_remaining_s"], 9.0)
        self.assertEqual(self.h.post("/api/tuning", {"travel": 40})[0], 403)
        self.h.settle_descent_now()
        self.assertEqual(self.power("lift")[0], 200)

    def test_cdc_estop_blocks_lift_until_parked(self) -> None:
        self.lift("cdc")
        self.assertEqual(self.power("estop")[0], 200)
        self.assertFalse(self.h.state()["rig_down"])
        self.h.settle_descent_now()
        self.assert_lift_refused()
        self.h.cdc.clear()
        self.assertEqual(self.power("park")[0], 200)
        self.assertEqual(self.h.state()["power_state"], "PARKING")
        self.assertTrue(self.h.cdc.lines()[0][1].startswith("G 0 100 "), self.h.cdc.lines())
        self.assert_lift_refused()
        self.h.settle_descent_now()
        self.assertEqual(self.h.state()["power_state"], "PARKED")
        self.assertEqual(self.power("lift")[0], 200)

    def test_transport_switch_keeps_rig_height(self) -> None:
        self.lift()
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertEqual(self.h.state()["power_state"], "PARKING")
        self.assert_lift_refused()
        self.assertEqual(self.h.post("/api/transport", {"mode": "sim"})[0], 200)
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assert_lift_refused()

    def test_transport_switch_after_cdc_estop_stays_raised(self) -> None:
        self.lift("cdc")
        self.assertEqual(self.power("estop")[0], 200)
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertEqual(self.h.state()["power_state"], "ESTOPPED")
        self.assert_lift_refused()

    def test_transport_switch_from_paused_cdc_restores_velocity_before_park(self) -> None:
        self.lift("cdc")
        self.assertEqual(self.power("pause")[0], 200)
        self.assertTrue(self.h.cdc.wait_for(lambda p: any(b.strip() == b"P 1" for _, b in p)))
        self.h.cdc.clear()
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertTrue(self.h.cdc.wait_for(lambda p: len(p) >= 4))
        self.assertEqual([ln for _, ln in self.h.cdc.lines()], [LIFT_G] + ["P 2"] * 3)

    def test_calibration_refused_while_rig_is_raised(self) -> None:
        self.lift("cdc")
        self.assertEqual(self.power("estop")[0], 200)
        self.assertEqual(self.h.post("/api/safety", {"detached_bench_mode": True})[0], 200)
        with tempfile.NamedTemporaryFile() as fake_py, mock.patch.object(server, "LEGACY_PY", Path(fake_py.name)), \
                mock.patch.object(server.subprocess, "Popen", side_effect=AssertionError("calibration launched")):
            st, body = self.h.post("/api/calibration/run", {"board": "56", "axis": "axis1", "confirmed_safe": True})
        self.assertEqual(st, 403, body)
        self.assertIn("Park (P2) first", body["error"])

    def test_estop_during_calibration_setup_cancels_the_launch(self) -> None:
        rig = self.h.rig
        rig.detached_bench_mode = True

        def estop_then_rearm_bench_mode() -> None:
            self.assertEqual(self.power("estop")[0], 200)
            rig.detached_bench_mode = True

        with tempfile.NamedTemporaryFile() as fake_py, mock.patch.object(server, "LEGACY_PY", Path(fake_py.name)), \
                mock.patch.object(rig, "stop_spin_monitor", side_effect=estop_then_rearm_bench_mode), \
                mock.patch.object(server.subprocess, "Popen", side_effect=AssertionError("calibration launched")):
            st, body = self.h.post("/api/calibration/run", {"board": "56", "axis": "axis1", "confirmed_safe": True})
        self.assertEqual(st, 403, body)

    def test_cdc_estop_freezes_a_descent_and_keeps_the_rig_raised(self) -> None:
        self.lift("cdc")
        self.assertEqual(self.power("park")[0], 200)
        self.assertGreater(self.h.state()["park_remaining_s"], 9.0)
        self.assertEqual(self.power("estop")[0], 200)
        self.h.settle_descent_now()
        self.assertFalse(self.h.state()["rig_down"])

    def test_park_waits_longer_when_velocity_restore_fails(self) -> None:
        self.lift("cdc")
        self.assertEqual(self.power("pause")[0], 200)
        real = self.h.rig.send_raw
        with mock.patch.object(self.h.rig, "send_raw",
                               side_effect=lambda line, **k: (False, []) if line.startswith("G ") else real(line, **k)):
            self.assertEqual(self.power("park")[0], 200)
        self.assertGreater(self.h.state()["park_remaining_s"], 60.0)

    def test_estop_that_never_reaches_the_wire_reports_failure(self) -> None:
        self.lift()
        with mock.patch.object(self.h.rig, "send_raw", return_value=(False, [])):
            st, body = self.power("estop")
        self.assertEqual(st, 500, body)
        self.assertIn("AC CUTOFF", body["error"])
        self.h.settle_descent_now()
        self.assertFalse(self.h.state()["rig_down"])

    def test_estop_during_calibration_setup_keeps_the_usb_link(self) -> None:
        self.assertEqual(self.h.configure_cdc()[0], 200)
        self.arm()
        self.assertEqual(self.h.post("/api/safety", {"detached_bench_mode": True})[0], 200)
        self.h.cdc.clear()
        body = {"board": "56", "axis": "axis1", "confirmed_safe": True}
        with tempfile.NamedTemporaryFile() as fake_py, mock.patch.object(server, "LEGACY_PY", Path(fake_py.name)), \
                mock.patch.object(self.h.rig, "stop_spin_monitor", side_effect=self.estop), \
                mock.patch.object(server.subprocess, "Popen", side_effect=AssertionError("calibration launched")):
            st, res = self.h.post("/api/calibration/run", body)
        self.assertEqual(st, 403, res)
        self.assertEqual(self.h.state()["transport"], "cdc")
        self.assertEqual(self.cdc_commands(), ["P 1", "P 1"])

    def test_calibration_queued_ahead_of_an_estop_never_launches(self) -> None:
        self.assertEqual(self.h.configure_cdc()[0], 200)
        self.arm()
        self.assertEqual(self.h.post("/api/safety", {"detached_bench_mode": True})[0], 200)
        self.h.cdc.clear()
        body = {"board": "56", "axis": "axis1", "confirmed_safe": True}
        with tempfile.NamedTemporaryFile() as fake_py, mock.patch.object(server, "LEGACY_PY", Path(fake_py.name)), \
                mock.patch.object(server.subprocess, "Popen", side_effect=AssertionError("calibration launched")):
            results = self.queue_behind_a_running_command(lambda: self.h.post("/api/calibration/run", body), self.estop)
        self.assertEqual([st for st, _ in results], [403, 200])
        self.assertEqual(self.cdc_commands(), ["P 1", "P 1"])

    def assert_shutdown_lets_frames_finish(self, stop: Callable[[], Any], frames: int) -> None:
        self.lift()
        self.h.udp.clear()
        with self.hook_send("P2", self.h.rig.shutdown):
            self.assertEqual(stop()[0], 200)
        self.assertTrue(self.h.udp.wait_for(lambda p: sum(b.strip() == b"P2" for _, b in p) == frames))

    def test_commands_queued_behind_shutdown_are_refused(self) -> None:
        self.lift()
        self.assertEqual(self.power("pause")[0], 200)
        self.h.udp.clear()
        with self.hook_send("P2", self.arm_request, lambda: self.power("resume")) as results:
            self.h.rig.shutdown()
        self.assertEqual([st for st, _ in results], [403, 403])
        time.sleep(0.05)
        self.assertEqual([ln.strip() for _, ln in self.h.udp.lines()], ["P2"] * 3)
        self.assertFalse(self.h.rig.armed)

    def test_calibration_queued_ahead_of_shutdown_never_launches(self) -> None:
        self.assertEqual(self.h.configure_cdc()[0], 200)
        self.arm()
        self.assertEqual(self.h.post("/api/safety", {"detached_bench_mode": True})[0], 200)
        body = {"board": "56", "axis": "axis1", "confirmed_safe": True}
        with tempfile.NamedTemporaryFile() as fake_py, mock.patch.object(server, "LEGACY_PY", Path(fake_py.name)), \
                mock.patch.object(server.subprocess, "Popen", side_effect=AssertionError("calibration launched")) as popen:
            results = self.queue_behind_a_running_command(
                lambda: self.h.post("/api/calibration/run", body), self.h.rig.shutdown)
        self.assertEqual(results[0][0], 403)
        popen.assert_not_called()

    def test_shutdown_does_not_park_after_an_estop(self) -> None:
        self.lift("cdc")
        self.h.cdc.clear()
        with mock.patch.object(self.h.rig, "stop_proxy", side_effect=self.estop):
            self.h.rig.shutdown()
        self.assertEqual(self.cdc_commands(), ["P 1", "P 1"])

    def test_shutdown_lets_a_running_park_finish(self) -> None:
        self.assert_shutdown_lets_frames_finish(self.park, 3)

    def test_shutdown_lets_a_running_estop_finish(self) -> None:
        self.assert_shutdown_lets_frames_finish(self.estop, 5)

    def test_estop_during_shutdown_park_still_gets_the_link(self) -> None:
        self.lift("cdc")
        self.h.cdc.clear()
        with self.hook_send("P 2", self.estop) as results:
            self.h.rig.shutdown()
        self.assertEqual(results[0][0], 200)
        self.assertEqual(self.cdc_commands(), ["P 2", "P 1", "P 1"])

    def test_links_stay_open_while_an_estop_waits_its_turn(self) -> None:
        self.lift()
        rig = self.h.rig
        with mock.patch.object(rig, "_estops_running", 1):
            self.assertFalse(rig._close_handles(force=False))
            self.assertIsNotNone(rig.udp_sock)
            self.assertTrue(rig._close_handles(force=True))
        self.assertIsNone(rig.udp_sock)

    def test_estop_does_not_wait_for_a_park_that_waits_for_a_frame(self) -> None:
        self.lift("cdc")
        with ThreadPoolExecutor(2) as pool:
            with self.h.rig._a_tx_lock:
                self.h.cdc.clear()
                park = pool.submit(self.park)
                time.sleep(0.05)
                stop = pool.submit(self.estop)
                self.assertTrue(self.h.cdc.wait_for(lambda p: sum(b.strip() == b"P 1" for _, b in p) == 2, timeout=0.5))
            self.assertEqual((park.result()[0], stop.result()[0]), (403, 200))

    def test_cancelled_park_does_not_hold_up_the_estop(self) -> None:
        self.lift("cdc")
        self.h.cdc.clear()
        started = time.monotonic()
        with self.hook_send("P 2", self.estop, before=True):
            self.assertEqual(self.park()[0], 500)
        first_stop = min(ts for ts, ln in self.h.cdc.lines() if ln.startswith("P 1"))
        self.assertLess(first_stop - started, 0.13)

    def test_failed_auto_park_keeps_the_link_for_the_estop(self) -> None:
        for lost in (3, 2):
            with self.subTest(lost_frames=lost):
                self.h.land_and_confirm()
                self.assertEqual(self.h.configure_cdc()[0], 200)
                self.arm()
                self.assertEqual(self.power("lift")[0], 200)
                real, tries = self.h.rig.send_raw, []

                def lose(line: str, **k: Any) -> Any:
                    if line == "P 2":
                        tries.append(line)
                        if len(tries) <= lost:
                            return False, []
                    return real(line, **k)
                with mock.patch.object(self.h.rig, "send_raw", side_effect=lose):
                    st, body = self.switch_to_sim()
                self.assertEqual(st, 400, body)
                self.assertIn("AC cutoff", body["error"])
                self.assertEqual((self.h.state()["transport"], self.h.state()["rig_down"]), ("cdc", False))
                self.h.cdc.clear()
                self.assertEqual(self.estop()[0], 200)
                self.assertEqual(self.cdc_commands(), ["P 1", "P 1"])
                self.assertEqual(self.switch_to_sim()[0], 200, "A dead link must still be possible to leave")

    def test_shutdown_parks_a_raised_rig(self) -> None:
        self.lift()
        self.h.udp.clear()
        self.h.rig.shutdown()
        self.assertTrue(self.h.udp.wait_for(lambda p: sum(b.strip() == b"P2" for _, b in p) == 3))

    def test_estop_and_park_survive_failed_tcflush(self) -> None:
        self.lift("cdc")
        with mock.patch.object(server.termios, "tcflush", side_effect=termios.error(6, "Device not configured")):
            self.h.cdc.clear()
            self.assertEqual(self.power("estop")[0], 200)
            self.assertTrue(self.h.cdc.wait_for(lambda p: sum(b.strip() == b"P 1" for _, b in p) >= 2))
            self.assertEqual(self.power("park")[0], 200)
            self.assertTrue(self.h.cdc.wait_for(lambda p: sum(b.strip() == b"P 2" for _, b in p) >= 3))

    def test_disarm_during_lift_stops_the_rig(self) -> None:
        for mode, stop in (("udp", "P1"), ("cdc", "P 1")):
            with self.subTest(mode=mode):
                self.assertEqual((self.h.configure_udp if mode == "udp" else self.h.configure_cdc)()[0], 200)
                self.arm()
                self.assertEqual(self.power("lift")[0], 200)
                rx = self.h.udp if mode == "udp" else self.h.cdc
                self.assertTrue(rx.wait_for(lambda p: any(re.search(rb"(^|\r)P ?3\r", b) for _, b in p)))
                rx.clear()
                self.assertEqual(self.h.post("/api/safety", {"armed": False})[0], 200)
                self.assertTrue(rx.wait_for(lambda p: len(p) >= 2), "Disarm during LIFTING sent no stop")
                self.assertEqual([ln for _, ln in rx.lines()], [stop] * 2)
                self.arm()
                self.h.settle_lift_now()
                self.assertEqual(self.h.state()["power_state"], "ESTOPPED")
                self.assertEqual([ln for _, ln in rx.lines()], [stop] * 2)
                self.assert_lift_refused()
                self.assertEqual(self.power("park")[0], 200)
                self.h.settle_descent_now()

    def start_forwarding(self) -> tuple[int, socket.socket]:
        port = allocate_free_udp_port()
        self.assertEqual(
            self.h.post("/api/proxy", {"enabled": True, "listen_port": port, "forward": True, "scale": 1.0})[0], 200)
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sender.close)
        return port, sender

    def test_silent_flypt_source_never_opens_a_latch_gap(self) -> None:
        self.lift()
        port, sender = self.start_forwarding()
        self.h.udp.clear()
        time.sleep(0.6)
        sender.sendto(b"A 50000 50000 50000 50000 50000 50000\r", ("127.0.0.1", port))
        time.sleep(0.6)
        frames = [(ts, parse_udp_a_frame(b.decode())) for ts, b in self.h.udp.snapshot() if is_a_frame_cmd(b.decode())]
        gaps = [b[0] - a[0] for a, b in zip(frames, frames[1:])]
        self.assertGreaterEqual(len(frames), 8)
        self.assertLess(max(gaps), 0.150, gaps)
        self.assertEqual(frames[-1][1]["axes"], [int(round(v)) for v in self.h.state()["axes_u16"]])
        self.assertLess(frames[-1][1]["axes"][0], 34000, "Hold frames must not keep moving toward a stale FlyPT target")

    def test_flypt_frame_after_stall_unlatches(self) -> None:
        self.lift()
        port, sender = self.start_forwarding()
        with self.h.rig._a_tx_lock:
            self.h.udp.clear()
            time.sleep(0.2)
            sender.sendto(b"A 33000 33000 33000 33000 33000 33000\r", ("127.0.0.1", port))
            time.sleep(0.05)
        self.assertTrue(self.h.udp.wait_for(lambda p: any(b.strip() == b"P0" for _, b in p), timeout=1.0))
        lines = [ln for _, ln in self.h.udp.lines()]
        self.assertTrue(is_a_frame_cmd(lines[0]), lines)

    def test_udp_outage_holds_output_and_unlatches_on_recovery(self) -> None:
        self.lift()
        self.assertEqual(self.h.post("/api/pose", {"heave": 110.0})[0], 200)
        time.sleep(0.2)
        with self.h.rig._io_lock:
            real, self.h.rig.udp_sock = self.h.rig.udp_sock, _DeadSocket()
        last_sent = parse_udp_a_frame([ln for _, ln in self.h.udp.lines() if is_a_frame_cmd(ln)][-1])["axes"]
        time.sleep(0.5)
        self.assertLessEqual(abs(self.h.state()["axes_u16"][0] - last_sent[0]), 2, "Output ran ahead of the rig")
        self.h.udp.clear()
        with self.h.rig._io_lock:
            self.h.rig.udp_sock = real
        self.assertTrue(self.h.udp.wait_for(lambda p: any(b.strip() == b"P0" for _, b in p), timeout=1.0))
        first = parse_udp_a_frame(self.h.udp.lines()[0][1])
        self.assertLess(abs(first["axes"][0] - last_sent[0]), 1500, "Unslewed jump after outage")

    def test_failed_park_holds_position_on_rearm(self) -> None:
        self.lift()
        self.assertEqual(self.h.post("/api/pose", {"heave": 60.0})[0], 200)
        time.sleep(1.2)
        before = self.h.state()["axes_u16"]
        self.assertGreater(before[0], 38000)
        with mock.patch.object(self.h.rig, "send_raw", return_value=(False, [])):
            self.assertEqual(self.power("park")[0], 500)
        st = self.h.state()
        self.assertEqual((st["power_state"], st["armed"], st["rig_down"]), ("PAUSED", False, False))
        self.h.udp.clear()
        self.arm()
        self.assertEqual(self.power("resume")[0], 200)
        first = next(parse_udp_a_frame(ln) for _, ln in self.h.udp.lines() if is_a_frame_cmd(ln))
        self.assertLessEqual(abs(first["axes"][0] - before[0]), 50)

    def test_failed_park_restores_the_frame_that_was_in_flight(self) -> None:
        self.lift()
        rig, real_batch, in_flight = self.h.rig, self.h.rig.send_udp_batch, threading.Event()

        def slow_batch(lines: list[str], **k: Any) -> bool:
            sent = real_batch(lines, **k)
            in_flight.set()
            time.sleep(0.1)
            return sent
        self.assertEqual(self.h.post("/api/pose", {"heave": 110.0})[0], 200)
        with mock.patch.object(rig, "send_udp_batch", side_effect=slow_batch), \
                mock.patch.object(rig, "send_raw", return_value=(False, [])):
            in_flight.clear()
            self.assertTrue(in_flight.wait(1.0))
            self.assertEqual(self.power("park")[0], 500)
        sent = [parse_udp_a_frame(ln) for _, ln in self.h.udp.lines() if is_a_frame_cmd(ln)][-1]["axes"]
        self.assertLessEqual(max(abs(a - b) for a, b in zip(sent, self.h.state()["axes_u16"])), 1)

    def test_flypt_frames_and_keepalives_share_one_slew_limit(self) -> None:
        self.lift()
        port, sender = self.start_forwarding()
        for period, target, reached in ((0.05, 45000, 41000), (0.1, 32000, None)):
            with self.subTest(period=period):
                self.h.udp.clear()
                for _ in range(24):
                    sender.sendto(f"A {' '.join([str(target)] * 6)}\r".encode(), ("127.0.0.1", port))
                    time.sleep(period)
                frames = [(ts, parse_udp_a_frame(b.decode())["axes"], self.h.rig.max_slew_u16_per_sec)
                          for ts, b in self.h.udp.snapshot() if is_a_frame_cmd(b.decode())]
                if reached:
                    self.assertGreater(frames[-1][1][0], reached, "Keepalives slowed FlyPT motion down")
                self.assertEqual(check_slew_sequence(frames, jitter_s=0.012), [])

    def test_partial_park_tx_is_not_reported_as_descending(self) -> None:
        self.lift()
        results = iter([(True, [])])
        with mock.patch.object(self.h.rig, "send_raw",
                               side_effect=lambda line, **k: next(results, (False, [])) if line == "P2" else (False, [])):
            self.assertEqual(self.power("park")[0], 500)
        st = self.h.state()
        self.assertEqual((st["power_state"], st["rig_down"]), ("ESTOPPED", False))
        self.h.settle_descent_now()
        self.assert_lift_refused()

    def test_estop_during_cdc_park_is_the_last_word(self) -> None:
        self.lift("cdc")
        self.h.cdc.clear()
        park = threading.Thread(target=self.power, args=("park",), daemon=True)
        park.start()
        self.assertTrue(self.h.cdc.wait_for(lambda p: any(b.strip() == b"P 2" for _, b in p)))
        self.assertEqual(self.power("estop")[0], 200)
        park.join(2.0)
        time.sleep(0.12)
        lines = [ln for _, ln in self.h.cdc.lines()]
        self.assertNotIn("P 2", lines[lines.index("P 1"):], lines)
        st = self.h.state()
        self.assertEqual((st["power_state"], st["rig_down"]), ("ESTOPPED", False))

    @contextmanager
    def hook_send(self, match: str, *calls: Callable[[], Any], nth: int = 1, before: bool = False) -> Iterator[list[Any]]:
        """Around the nth matching frame, start each call on its own thread, 50 ms apart. Yields their results."""
        real, seen = self.h.rig.send_raw, []
        results: list[Any] = [None] * len(calls)
        workers: list[threading.Thread] = []

        def overlap() -> None:
            for i, call in enumerate(calls):
                workers.append(threading.Thread(target=lambda i=i, call=call: results.__setitem__(i, call()), daemon=True))
                workers[-1].start()
                time.sleep(0.05)

        def send(line: str, **k: Any) -> Any:
            hit = line.startswith(match)
            if hit:
                seen.append(line)
            hit = hit and len(seen) == nth
            if hit and before:
                overlap()
            res = real(line, **k)
            if hit and not before:
                overlap()
            return res
        with mock.patch.object(self.h.rig, "send_raw", side_effect=send):
            yield results
            for worker in workers:
                worker.join(5.0)
        self.assertEqual(len(workers), len(calls), f"{match!r} frame {nth} never went out")

    def switch_to_sim(self) -> tuple[int, dict[str, Any]]:
        return self.h.post("/api/transport", {"mode": "sim"})

    def disarm(self) -> tuple[int, dict[str, Any]]:
        return self.h.post("/api/safety", {"armed": False})

    def estop(self) -> tuple[int, dict[str, Any]]:
        return self.power("estop")

    def park(self) -> tuple[int, dict[str, Any]]:
        return self.power("park")

    def cdc_commands(self) -> list[str]:
        time.sleep(0.05)
        return [ln.strip()[:3] for _, ln in self.h.cdc.lines() if ln.startswith(("G", "P", "x"))]

    def test_transport_switch_waits_for_park_and_estop_frames(self) -> None:
        for stop, frames in ((self.park, 3), (self.estop, 5)):
            for switch in (self.switch_to_sim, self.h.configure_cdc):
                with self.subTest(stop=stop.__name__, switch=switch.__name__):
                    self.h.land_and_confirm()
                    self.lift()
                    self.h.udp.clear()
                    self.h.cdc.clear()
                    with self.hook_send("P2", switch):
                        self.assertEqual(stop()[0], 200)
                    self.assertTrue(self.h.udp.wait_for(lambda p: sum(b.strip() == b"P2" for _, b in p) == frames))
                    self.assertEqual(self.cdc_commands(), [])

    def test_queued_switch_cannot_take_the_link_from_an_estop(self) -> None:
        self.assertEqual(self.h.configure_cdc()[0], 200)
        self.arm()
        self.assertEqual(self.power("lift")[0], 200)
        with self.hook_send("P 1", self.switch_to_sim, self.estop, before=True) as results:
            self.assertEqual(self.disarm()[0], 200)
        self.assertEqual([st for st, _ in results], [403, 200])
        self.assertEqual(self.cdc_commands(), ["G 0", "P 3", "P 1", "P 1"])

    def test_auto_park_goes_out_after_a_pending_freeze(self) -> None:
        self.lift("cdc")
        self.h.cdc.clear()
        with self.hook_send("P 1", self.switch_to_sim, before=True) as results:
            self.assertEqual(self.disarm()[0], 200)
        self.assertEqual(results[0][0], 200)
        self.assertEqual(self.cdc_commands(), ["P 1", "P 1", "G 0", "P 2", "P 2", "P 2"])

    def test_failed_park_does_not_undo_a_newer_one(self) -> None:
        self.lift()
        real, tries = self.h.rig.send_raw, []

        def fail_first_three(line: str, **k: Any) -> Any:
            if line == "P2":
                tries.append(line)
                if len(tries) <= 3:
                    return False, []
            return real(line, **k)
        with mock.patch.object(self.h.rig, "send_raw", side_effect=fail_first_three):
            with self.hook_send("P2", self.park, before=True) as results:
                self.assertEqual(self.park()[0], 500)
        self.assertEqual(results[0][0], 200)
        self.assertEqual(self.h.state()["power_state"], "PARKING")

    def test_estop_blocks_commands_until_its_cleanup_ends(self) -> None:
        self.lift("cdc")
        self.h.cdc.clear()
        during: list[Any] = []

        def slow_cleanup() -> tuple[bool, bool]:
            during.append(self.park())
            return False, True
        with mock.patch.object(self.h.rig, "_kill_fibre_procs", side_effect=slow_cleanup):
            self.assertEqual(self.estop()[0], 200)
        self.assertEqual(during[0][0], 403)
        self.assertEqual(self.cdc_commands(), ["P 1", "P 1"])

    def test_usb_park_cannot_lower_a_rig_lifted_over_ethernet(self) -> None:
        self.lift()
        with mock.patch.object(self.h.rig, "send_raw", return_value=(False, [])):
            self.assertEqual(self.power("estop")[0], 500)
        self.assertEqual(self.h.configure_cdc()[0], 200)
        self.assertEqual(self.power("park")[0], 200)
        self.h.settle_descent_now()
        self.assertEqual(self.h.state()["power_state"], "ESTOPPED")
        self.arm()
        st, body = self.power("lift")
        self.assertEqual(st, 403)
        self.assertIn("lifted over UDP", body["error"])
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertEqual(self.power("park")[0], 200)
        self.h.settle_descent_now()
        self.assert_lift_refused()  # A new UDP session proves nothing until c8 has answered on it
        self.assertEqual(self.h.post("/api/query", {"cmd": "c8"})[0], 200)
        self.assertEqual(self.power("park")[0], 200)
        self.h.settle_descent_now()
        self.arm()
        self.assertEqual(self.power("lift")[0], 200)

    def test_estop_racing_a_velocity_restore_keeps_it_marked_crushed(self) -> None:
        for action in ("park", "lift"):
            with self.subTest(action=action):
                self.h.land_and_confirm()
                self.assertEqual(self.h.configure_cdc()[0], 200)
                self.arm()
                with self.h.rig.lock:
                    self.h.rig._mark_crushed_locked()
                with self.hook_send("G ", self.estop):
                    self.assertEqual(self.power(action)[0], 500)
                self.assertIn(self.h.rig.link.session_id, self.h.rig.crushed_by[CDC_BOARD])

    def test_restoring_one_link_does_not_restore_the_other(self) -> None:
        self.lift("cdc")
        self.assertEqual(self.power("estop")[0], 200)
        self.assertEqual(self.h.configure_udp()[0], 200)
        self.assertEqual(self.power("park")[0], 200)
        self.assertEqual(self.h.configure_cdc()[0], 200)
        self.h.cdc.clear()
        self.assertEqual(self.power("park")[0], 200)
        self.assertTrue(self.h.cdc.wait_for(lambda p: sum(b.strip() == b"P 2" for _, b in p) == 3))
        self.assertEqual(self.cdc_commands(), ["G 0", "P 2", "P 2", "P 2"])

    def test_console_cannot_smuggle_or_run_unsafe_commands_while_raised(self) -> None:
        self.lift("cdc")
        self.assertEqual(self.h.post("/api/safety", {"detached_bench_mode": True})[0], 200)
        self.h.cdc.clear()
        for cmd, status in (("E2 0.5!P 3", 400), ("C 8 0!P 3", 400), ("C 3 0", 403), ("C 4 0", 403)):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.h.post("/api/query", {"cmd": cmd})[0], status)
        time.sleep(0.05)
        self.assertEqual([ln for _, ln in self.h.cdc.lines() if not ln.startswith("A ")], [])
        self.assertEqual(self.h.post("/api/query", {"cmd": "C 8 0"})[0], 200)

    def test_x_move_is_refused_until_the_descent_ends(self) -> None:
        self.lift("cdc")
        self.assertEqual(self.h.post("/api/safety", {"detached_bench_mode": True})[0], 200)
        self.assertEqual(self.park()[0], 200)
        self.h.cdc.clear()
        moves = (("/api/test_move", {"motor": 0, "pos": 100.0, "speed": 100.0}), ("/api/query", {"cmd": "x 0 100 1"}))
        for path, body in moves:
            self.assertEqual(self.h.post(path, body)[0], 403, path)
        self.assertEqual(self.cdc_commands(), [])
        self.h.settle_descent_now()
        for path, body in moves:
            self.assertEqual(self.h.post(path, body)[0], 200, path)

    def test_second_disarm_does_not_cancel_the_first_stop(self) -> None:
        self.assertEqual(self.h.configure_cdc()[0], 200)
        self.arm()
        self.assertEqual(self.power("lift")[0], 200)
        with self.hook_send("P 1", self.disarm, before=True) as results:
            self.assertEqual(self.disarm()[0], 200)
        self.assertEqual(results[0][0], 200)
        self.assertEqual(self.cdc_commands(), ["G 0", "P 3", "P 1", "P 1"])

    def test_park_requested_during_disarm_goes_out_after_the_freeze(self) -> None:
        self.lift("cdc")
        self.h.cdc.clear()
        with self.hook_send("P 1", self.park) as results:
            self.assertEqual(self.disarm()[0], 200)
        self.assertEqual(results[0][0], 200)
        self.assertEqual(self.cdc_commands(), ["P 1", "P 1", "G 0", "P 2", "P 2", "P 2"])

    def test_arm_and_lift_during_estop_are_refused(self) -> None:
        self.assertEqual(self.h.configure_udp()[0], 200)
        with self.hook_send("P2", self.arm_request, lambda: self.power("lift"), nth=5) as results:
            self.assertEqual(self.estop()[0], 200)
        self.assertEqual([st for st, _ in results], [403, 403])
        self.assertNotIn("P3", self.h.udp.commands())
        self.assertEqual(self.h.state()["power_state"], "ESTOPPED")

    def queue_behind_a_running_command(self, *calls: Callable[[], Any]) -> list[Any]:
        with self.h.rig._command_lock:
            pool = ThreadPoolExecutor(len(calls))
            waiting = []
            for call in calls:
                waiting.append(pool.submit(call))
                time.sleep(0.05)
        self.addCleanup(pool.shutdown)
        return [w.result(5.0) for w in waiting]

    def test_command_queued_ahead_of_an_estop_is_refused(self) -> None:
        self.assertEqual(self.h.configure_udp()[0], 200)
        bench = lambda: self.h.post("/api/safety", {"detached_bench_mode": True})  # noqa: E731
        results = self.queue_behind_a_running_command(self.arm_request, bench, self.park, self.estop)
        self.assertEqual([st for st, _ in results], [403, 403, 403, 200])
        st = self.h.state()
        self.assertEqual((st["armed"], st["detached_bench_mode"]), (False, False))

    def test_disarm_and_estop_together_send_one_freeze(self) -> None:
        self.lift("cdc")
        self.h.cdc.clear()
        self.assertEqual([st for st, _ in self.queue_behind_a_running_command(self.disarm, self.estop)], [200, 200])
        self.assertEqual(self.cdc_commands(), ["P 1", "P 1"])

    def test_estop_during_auto_park_keeps_the_old_link(self) -> None:
        self.lift("cdc")
        self.h.cdc.clear()
        with self.hook_send("P 2", self.estop) as results:
            self.assertEqual(self.switch_to_sim()[0], 403)
        self.assertEqual(results[0][0], 200)
        self.assertEqual(self.cdc_commands(), ["P 2", "P 1", "P 1"])

    def test_resume_waits_for_a_pending_freeze(self) -> None:
        self.lift("cdc")
        self.h.cdc.clear()
        with self.hook_send("P 1", lambda: self.power("resume"), before=True) as results:
            self.assertEqual(self.power("pause")[0], 200)
        self.assertEqual(results[0][0], 200)
        self.assertEqual(self.cdc_commands(), ["P 1", "G 0", "P 0"])

    def arm_request(self) -> tuple[int, dict[str, Any]]:
        return self.h.post("/api/safety", {"armed": True})

    def test_park_requested_during_estop_does_not_move_the_rig_afterwards(self) -> None:
        self.lift("cdc")
        self.h.cdc.clear()
        with self.hook_send("P 1", self.park) as results:
            self.assertEqual(self.estop()[0], 200)
        self.assertEqual(results[0][0], 403)
        self.assertEqual(self.cdc_commands(), ["P 1", "P 1"])

    def test_partial_usb_frame_after_a_stall_does_not_buy_a_bigger_step(self) -> None:
        self.lift("cdc")
        rig, real, failed = self.h.rig, self.h.rig.send_raw, threading.Event()

        def stall_then_fail_once(line: str, **k: Any) -> Any:
            if failed.is_set():
                return real(line, **k)
            if line.startswith("A 1 "):
                time.sleep(0.25)
            if line.startswith("A 4 "):
                failed.set()
                return False, []
            return real(line, **k)
        with rig._a_tx_lock:
            self.assertEqual(self.h.post("/api/pose", {"heave": 110.0})[0], 200)
            self.h.cdc.clear()
        with mock.patch.object(rig, "send_raw", side_effect=stall_then_fail_once):
            self.assertTrue(failed.wait(2.0))
            time.sleep(0.2)
        axis1 = [(ts, [int(ln.split()[2])] * 6, rig.max_slew_u16_per_sec)
                 for ts, ln in self.h.cdc.lines() if ln.startswith("A 1 ")]
        self.assertGreaterEqual(len(axis1), 3)
        self.assertEqual(check_slew_sequence(axis1, jitter_s=0.012), [])

    def test_estop_after_the_last_park_frame_leaves_no_descent_timer(self) -> None:
        self.lift("cdc")
        with self.hook_send("P 2", self.estop, nth=3):
            self.assertEqual(self.power("park")[0], 500)
        self.h.settle_descent_now()
        self.assertFalse(self.h.state()["rig_down"])

    def test_single_estop_frame_is_not_a_descent(self) -> None:
        self.lift()
        real, calls = self.h.rig.send_raw, []

        def only_first(line: str, **k: Any) -> Any:
            calls.append(line)
            return real(line, **k) if len(calls) == 1 else (False, [])
        with mock.patch.object(self.h.rig, "send_raw", side_effect=only_first):
            self.assertEqual(self.power("estop")[0], 500, "A lone P2 can be swallowed, so this E-STOP is not proven")
        self.h.settle_descent_now()
        self.assertFalse(self.h.state()["rig_down"])

    def test_cdc_disarm_while_lifted_freezes_the_rig(self) -> None:
        self.lift("cdc")
        self.assertEqual(self.h.post("/api/safety", {"armed": False})[0], 200)
        self.assertTrue(self.h.cdc.wait_for(lambda p: any(b.strip() == b"P 1" for _, b in p)))

    def test_resume_fails_when_the_unlatch_is_lost(self) -> None:
        self.lift()
        self.assertEqual(self.power("pause")[0], 200)
        real = self.h.rig.send_raw
        with mock.patch.object(self.h.rig, "send_raw",
                               side_effect=lambda line, **k: (False, []) if line == "P0" else real(line, **k)):
            self.assertEqual(self.power("resume")[0], 500)
        self.assertEqual(self.h.state()["power_state"], "PAUSED")

    def test_stalled_send_does_not_buy_a_bigger_step(self) -> None:
        self.lift()
        self.assertEqual(self.h.post("/api/proxy", {"enabled": False})[0], 200)
        rig = self.h.rig
        self.assertEqual(self.h.post("/api/pose", {"heave": 110.0})[0], 200)
        with rig._io_lock:
            time.sleep(0.3)
            queued = threading.Thread(target=rig._step_slew_and_send, args=(0.07,), daemon=True)
            queued.start()
            time.sleep(0.05)
            self.h.udp.clear()
        queued.join(2.0)
        time.sleep(0.15)
        frames = [(ts, parse_udp_a_frame(b.decode())["axes"], rig.max_slew_u16_per_sec)
                  for ts, b in self.h.udp.snapshot() if is_a_frame_cmd(b.decode())]
        self.assertGreaterEqual(len(frames), 2)
        self.assertEqual(check_slew_sequence(frames, jitter_s=0.01), [])

    def test_partial_usb_frame_keeps_the_axes_that_went_out(self) -> None:
        self.lift("cdc")
        real, cut_off = self.h.rig.send_raw, threading.Event()

        def drop_axis_4(line: str, **k: Any) -> Any:
            if line.startswith("A 4 "):
                cut_off.set()
                return False, []
            return real(line, **k)
        with self.h.rig._a_tx_lock:
            before = list(self.h.rig.output_axes_u16)
            self.assertEqual(self.h.post("/api/pose", {"heave": 110.0})[0], 200)
        with mock.patch.object(self.h.rig, "send_raw", side_effect=drop_axis_4):
            self.assertTrue(cut_off.wait(1.0))
            with self.h.rig._a_tx_lock:
                out = list(self.h.rig.output_axes_u16)
        self.assertGreater(out[0], before[0])
        self.assertEqual(out[3:], before[3:])

    def test_stop_during_a_queued_frame_holds_the_last_sent_position(self) -> None:
        stops = {"disarm": lambda: self.h.post("/api/safety", {"armed": False}), "pause": lambda: self.power("pause")}
        for name, stop in stops.items():
            with self.subTest(stop=name):
                self.lift()
                self.assertEqual(self.h.post("/api/pose", {"heave": 110.0})[0], 200)
                time.sleep(0.2)
                with self.h.rig._io_lock:
                    time.sleep(0.1)
                    self.assertEqual(stop()[0], 200)
                time.sleep(0.1)
                sent = [parse_udp_a_frame(ln) for _, ln in self.h.udp.lines() if is_a_frame_cmd(ln)][-1]["axes"]
                held = self.h.state()["target_axes_u16"]
                self.assertLessEqual(max(abs(a - b) for a, b in zip(sent, held)), 1)
                self.assertEqual(self.power("park")[0], 200)
                self.h.settle_descent_now()

    def test_calibration_started_during_auto_park_blocks_usb_open(self) -> None:
        self.lift()
        with self.hook_send("P2", lambda: self.h.rig.cal_status.update(running=True)):
            st, body = self.h.configure_cdc()
        self.h.rig.cal_status["running"] = False
        self.assertEqual(st, 403, body)
        self.assertIsNone(self.h.rig.cdc_fd)

    def test_unlatch_queued_on_io_lock_is_dropped_by_estop(self) -> None:
        for mode, cmd in (("udp", "P0"), ("cdc", "P 0")):
            with self.subTest(mode=mode):
                self.lift(mode)
                rig, results = self.h.rig, []
                with rig._io_lock:
                    epoch = rig._tx_epoch
                    queued = threading.Thread(target=lambda: results.append(rig.send_raw(cmd, require_epoch=epoch)))
                    queued.start()
                    time.sleep(0.05)
                    rig._tx_epoch += 1
                queued.join(2.0)
                self.assertEqual(results, [(False, [])])
                self.assertEqual(self.power("park")[0], 200)
                self.h.settle_descent_now()

    def test_a_frame_queued_on_io_lock_is_dropped_by_estop(self) -> None:
        for mode in ("udp", "cdc"):
            with self.subTest(mode=mode):
                self.lift(mode)
                rx = self.h.udp if mode == "udp" else self.h.cdc
                with self.h.rig._io_lock:
                    time.sleep(0.12)
                    rx.clear()
                    stop = threading.Thread(target=self.power, args=("estop",), daemon=True)
                    stop.start()
                    deadline = time.monotonic() + 1.0
                    while self.h.rig.power_state != "ESTOPPED" and time.monotonic() < deadline:
                        time.sleep(0.005)
                stop.join(2.0)
                time.sleep(0.1)
                self.assertFalse([ln for _, ln in rx.lines() if is_a_frame_cmd(ln)], rx.lines())
                self.assertEqual(self.power("park")[0], 200)
                self.h.settle_descent_now()


# ---------------------------------------------------------------------------
# 6. The Real Controller Against Three Simulated 0.4.8-dev Boards in Virtual Time
# ---------------------------------------------------------------------------

UNKNOWN = dict.fromkeys(BOARD_SERIALS, math.inf)


class _FastEvent(threading.Event):
    """Keeps the worker loop's 10 ms idle wait from dominating a run in virtual time."""

    def wait(self, timeout: float | None = None) -> bool:
        return super().wait(timeout if timeout is None else min(timeout, 0.001))


@dataclass
class SentFrame:
    clock_s: float
    real_s: float
    transport: str
    text: str


class FirmwareWorld:
    """
    A RigController and a FakeODriveCluster on one FakeClock. Virtual time moves only after the simulator has taken in
    every byte sent so far, and check() holds the end-state oracle: believed down means down, with no firmware hazard.
    """

    def __init__(self, cdc_board: int = 120) -> None:
        self.clock = FakeClock()
        self.cluster = FakeODriveCluster(self.clock, cdc_board_id=cdc_board)
        self.mute = False
        self.sent: list[SentFrame] = []
        self.believed_down_checks = 0
        self._expected = dict.fromkeys(BOARD_SERIALS, 0)
        self._taken_in = dict.fromkeys(BOARD_SERIALS, 0)
        for board_id, board in self.cluster.boards.items():
            board.feed = self._counting_feed(board_id, board.feed)  # type: ignore[method-assign]
        self._dead_bridge = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._dead_bridge.bind(("127.0.0.1", 0))

        self.rig = server.RigController(clock=self.clock, sleep=self._sleep, allow_test_cdc=True,
                                        serial_factory=lambda _port: DupStream(self.cluster.cdc.fileno()))
        self.rig._stop_event = _FastEvent()
        self.rig.subscribers.append(queue.Queue(maxsize=1))
        self._ticks = 0
        self._real_advance, self.rig._advance_power_state_locked = self.rig._advance_power_state_locked, self._count_tick
        self._real_transmit, self.rig._transmit = self.rig._transmit, self._spy_transmit

    def _counting_feed(self, board_id: int, feed: Callable[[bytes], list[bytes]]) -> Callable[[bytes], list[bytes]]:
        def wrapped(data: bytes) -> list[bytes]:
            replies = feed(data)
            self._taken_in[board_id] += len(data)
            return [] if self.mute else replies
        return wrapped

    def _count_tick(self, now: float) -> bool:
        self._ticks += 1
        return self._real_advance(now)

    def _spy_transmit(self, link: server.LinkSession, payload: bytes, *args: Any) -> bool:
        ok = self._real_transmit(link, payload, *args)
        if ok:
            for board in self._reached_by(link):
                self._expected[board] += len(payload)
            self.sent.append(SentFrame(self.clock(), time.monotonic(), link.transport, payload.decode()))
        return ok

    def _reached_by(self, link: server.LinkSession) -> list[int]:
        if link.transport == "cdc":
            return [self.cluster.cdc_board_id]
        return list(BOARD_SERIALS) if self.rig.udp_port == self.cluster.udp_port else []

    @staticmethod
    def wait_until(done: Callable[[], bool], what: str, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while not done():
            assert time.monotonic() < deadline, f"Timed out waiting for {what}"
            time.sleep(0.0005)

    def settle_wire(self) -> None:
        self.wait_until(lambda: all(self._taken_in[b] >= n for b, n in self._expected.items()), "the simulator to read the wire")

    def _sleep(self, dt: float) -> None:
        self.settle_wire()
        self.clock.sleep(dt)

    def _let_worker_react(self) -> None:
        seen = self._ticks
        self.wait_until(lambda: self._ticks >= seen + 2 or not self.rig._worker.is_alive(), "the worker loop")
        self.settle_wire()

    def run(self, seconds: float, step: float = 1.0) -> None:
        """Advance virtual time with a live browser heartbeat, checking the oracle at every step."""
        self._let_worker_react()
        end = self.clock() + seconds
        while self.clock() < end - 1e-9:
            self.rig.heartbeat()
            self.clock.advance(min(step, end - self.clock()))
            self.rig.heartbeat()
            self._let_worker_react()
            self.check()

    def check(self) -> None:
        self.settle_wire()
        with self.rig.lock:
            down = self.rig.live_rig_down
            positions = {axis: round(pos) for axis, pos in self.cluster.all_positions().items()}
            assert not down or self.cluster.all_down(tol=250.0), f"The server believes the rig is down at {positions}"
            state = (self.rig.transport, self.rig.power_state, down or self.rig.startup_park_assumed)
        assert state[0] == "sim" or state[1] != "PARKED" or state[2], "PARKED while raised"
        assert not self.cluster.violations(), self.cluster.violations()[:3]
        self.believed_down_checks += down

    def udp(self, dead: bool = False) -> None:
        port = self._dead_bridge.getsockname()[1] if dead else self.cluster.udp_port
        self.rig.configure_transport("udp", udp_ip="127.0.0.1", udp_port=port, udp_bind_ip="127.0.0.1")

    def cdc(self) -> None:
        self.rig.configure_transport("cdc")

    def plug(self, board: int) -> None:
        self.cluster.cdc_board_id, self.cluster.cdc_board = board, self.cluster.boards[board]

    def lines(self, clear: bool = False) -> list[str]:
        out = [ln for frame in list(self.sent) for ln in frame.text.strip().split("\r")]
        if clear:
            self.sent.clear()
        return out

    def ready(self) -> None:
        """Confirm the rig is parked and arm the open link."""
        self.rig.set_safety(confirm_parked=True)
        self.rig.set_safety(armed=True)

    def lift(self) -> None:
        self.rig.power_command("lift")
        self.run(10.5)

    def close(self) -> None:
        self.rig.shutdown()
        self.cluster.close()
        self._dead_bridge.close()


class SimCase(unittest.TestCase):
    CDC_BOARD_ID = 120

    def setUp(self) -> None:
        self.w = FirmwareWorld(self.CDC_BOARD_ID)
        self.addCleanup(self.w.close)
        self.rig = self.w.rig

    def refuses(self, exc: Any, fn: Callable[..., Any], *args: Any, has: str = "", **kwargs: Any) -> BaseException:
        with self.assertRaises(exc) as caught:
            fn(*args, **kwargs)
        self.assertIn(has, str(caught.exception))
        return caught.exception

    @contextmanager
    def failing_tx(self, match: str = ".", times: int = 10**6) -> Iterator[None]:
        """Payloads that match fail before any byte goes out."""
        real, left = self.rig._transmit, [times]

        def transmit(link: Any, payload: bytes, *args: Any) -> bool:
            if left[0] and re.search(match, payload.decode()):
                left[0] -= 1
                raise OSError("injected")
            return real(link, payload, *args)
        with mock.patch.object(self.rig, "_transmit", transmit):
            yield

    def height_state(self) -> tuple[Any, ...]:
        r = self.rig
        return dict(r.down_at), r.startup_park_assumed, dict(r.crushed_by), dict(r.lifted_by)

    def assert_lift_stays_refused(self, has: str = "Park (P2)") -> None:
        """Far past every timer, on an armed link, Lift is still refused and no P 3 goes out."""
        self.w.run(90, step=2.0)
        self.assertFalse(self.rig.live_rig_down)
        self.assertGreater(max(self.w.cluster.all_positions().values()), 250.0)
        self.rig.set_safety(armed=True)
        self.w.lines(clear=True)
        self.refuses(PermissionError, self.rig.power_command, "lift", has=has)
        self.assertEqual([ln for ln in self.w.lines() if re.match(r"P ?3", ln)], [])


class TestOperatorSessions(SimCase):
    """The failure sequences the plan's model checkers found, replayed end to end."""

    def test_mid_descent_usb_estop_then_dead_udp_park_never_unlocks_lift(self) -> None:
        r = self.rig
        self.w.cdc()
        self.w.ready()
        self.w.lift()
        r.power_command("park")
        self.w.run(4)
        r.power_command("estop")
        self.w.udp(dead=True)
        r.power_command("park")
        self.assert_lift_stays_refused()
        self.w.cdc()
        r.power_command("park")
        self.w.run(12)
        self.assertTrue(r.live_rig_down)
        r.set_safety(armed=True)
        self.w.lift()
        self.assertEqual(r.power_state, "LIFTED")

    def test_dead_udp_park_does_not_undo_a_usb_crush(self) -> None:
        r = self.rig
        self.w.cdc()
        self.w.ready()
        self.w.lift()
        r.power_command("estop")
        usb_session = r.link.session_id
        self.w.run(1)
        self.assertLess(self.w.cluster.boards[120].axes[0].vel_limit, 2000.0)
        self.w.udp(dead=True)
        r.power_command("park")
        self.assertEqual(r.crushed_by, {120: {usb_session}})
        self.assertFalse(r.live_rig_down)
        self.w.cdc()
        self.w.lines(clear=True)
        r.power_command("park")
        self.assertEqual(self.w.lines(), [LIFT_G, "P 2", "P 2", "P 2"])
        self.w.run(12)
        self.assertTrue(r.live_rig_down)

    def test_lift_on_one_bridge_cannot_be_parked_over_a_dead_one(self) -> None:
        r = self.rig
        self.w.udp()
        self.w.ready()
        self.w.lift()
        with self.failing_tx("P2"):
            self.refuses(server.CriticalStopFailure, self.w.udp, dead=True)
        self.w.udp(dead=True)
        r.power_command("park")
        r.console("c8")
        r.power_command("park")
        self.assert_lift_stays_refused(has="lifted over UDP")
        self.w.udp()
        r.console("c8")
        r.power_command("park")
        self.w.run(12)
        self.assertTrue(r.live_rig_down)

    def test_switch_to_a_dead_bridge_keeps_the_auto_park_timer(self) -> None:
        r = self.rig
        self.w.udp()
        self.w.ready()
        self.w.lift()
        self.w.udp(dead=True)
        landing = r.live_rig_down_at
        self.w.run(3)
        r.power_command("park")
        self.assertEqual(r.live_rig_down_at, landing, "A dead link must not restart or shorten the timer")
        r.set_safety(armed=True)
        self.refuses(PermissionError, r.power_command, "lift")

    def test_udp_pause_holds_every_board_within_150_ms(self) -> None:
        r = self.rig
        self.w.udp()
        self.w.ready()
        self.w.lift()
        r.set_pose({"heave": 100.0}, True, None)
        self.w.run(0.6, 0.02)
        before = self.w.cluster.all_positions()
        self.w.run(0.1, 0.02)
        self.assertTrue(all(self.w.cluster.all_positions()[a] > before[a] + 100 for a in before), "The rig must be moving")
        self.w.lines(clear=True)
        self.assertTrue(r.power_command("pause")["ok"])
        self.w.run(0.151, 0.01)
        held = self.w.cluster.all_positions()
        self.w.run(3.0, 0.1)
        self.assertEqual(self.w.lines(), [], "UDP Pause sends nothing: silence is what latches the boards")
        self.assertEqual(self.w.cluster.all_positions(), held)
        self.assertTrue(all(ax.hold_zero for b in self.w.cluster.boards.values() for ax in b.axes))

    def test_random_operator_sessions_never_believe_a_raised_rig_is_down(self) -> None:
        checks = 0
        for seed in range(6):
            with self.subTest(seed=seed):
                checks += self.random_session(random.Random(seed), steps=60)
        self.assertGreater(checks, 100, "The sessions hardly ever got the rig down, so they prove little")

    def random_session(self, rng: random.Random, steps: int) -> int:
        w = FirmwareWorld(rng.choice(sorted(BOARD_SERIALS)))
        rig, log = w.rig, []
        faults, real = [0], rig._transmit

        def flaky(*args: Any) -> bool:
            if faults[0] and rng.random() < 0.7:
                faults[0] -= 1
                raise OSError("injected")
            return real(*args)

        def confirm() -> None:
            if w.cluster.all_down():  # The operator looks before confirming
                rig.set_safety(confirm_parked=True)

        def replug() -> None:
            if rig.transport != "cdc":
                w.plug(rng.choice(sorted(BOARD_SERIALS)))

        def move() -> None:
            rig.set_pose({"heave": rng.uniform(-60.0, 60.0)}, None, None)
            w.run(0.4, 0.05)

        def deafen() -> None:
            w.mute = not w.mute

        rig._transmit = flaky
        ops: dict[str, tuple[int, Callable[[], Any]]] = {
            **{a: (n, lambda a=a: rig.power_command(a))
               for a, n in (("lift", 7), ("park", 6), ("estop", 3), ("pause", 2), ("resume", 2))},
            "arm": (7, lambda: rig.set_safety(armed=True)), "disarm": (2, lambda: rig.set_safety(armed=False)),
            "udp": (3, w.udp), "dead udp": (2, lambda: w.udp(dead=True)), "cdc": (3, w.cdc),
            "sim": (1, lambda: rig.configure_transport("sim")), "confirm": (5, confirm), "c8": (5, lambda: rig.console("c8")),
            "wait a little": (4, lambda: w.run(rng.uniform(0.05, 4.0))), "wait": (7, lambda: w.run(12)),
            "wait out a crawl": (2, lambda: w.run(82, 2.0)), "move": (3, move), "mute": (1, deafen),
            "lose frames": (2, lambda: faults.__setitem__(0, rng.randint(1, 6))), "replug": (1, replug),
        }
        try:
            for name in rng.choices(list(ops), [n for n, _ in ops.values()], k=steps):
                try:
                    ops[name][1]()
                    log.append(name)
                except (PermissionError, ValueError, RuntimeError) as exc:
                    log.append(f"{name} ({exc})"[:90])
                try:
                    w.check()
                except AssertionError as exc:
                    self.fail(f"{exc}\n  " + "\n  ".join(log[-20:]) + f"\n  {self.height_state()} wire={w.lines()[-12:]}")
            return w.believed_down_checks
        finally:
            faults[0] = 0
            w.close()


class TestHeightContracts(SimCase):
    def test_starts_fail_closed(self) -> None:
        self.assertEqual(
            self.height_state(),
            (UNKNOWN, True, {b: {0} for b in BOARD_SERIALS}, dict.fromkeys(BOARD_SERIALS)),
        )
        s = self.rig.get_snapshot()
        self.assertEqual((s["startup_park_assumed"], s["live_rig_down"], s["rig_down_remaining_s"], s["descent_timer_active"]),
                         (True, False, None, False))

    def test_startup_refusals_and_allowances(self) -> None:
        r = self.rig
        self.w.udp()
        r.apply_tuning({"travel": 60})  # RAM only while disarmed and never lifted
        self.assertEqual((r.tuning["travel"], self.w.lines()), (60, []))
        r.set_safety(armed=True)
        r.set_safety(detached_bench_mode=True)
        self.refuses(PermissionError, r.power_command, "lift", has="Confirm")
        self.refuses(PermissionError, r.apply_tuning, {"travel": 80})
        self.refuses(PermissionError, r.console, LIFT_G)
        self.assertEqual(r.tuning["travel"], 60)
        self.w.cdc()
        r.set_safety(armed=True)
        r.set_safety(detached_bench_mode=True)
        self.refuses(PermissionError, r.bench_move, 0, 100, 500)
        self.w.lines(clear=True)
        r.power_command("park")
        self.assertEqual(self.w.lines(), ["G 0 100 40 50 50 0 60", "P 2", "P 2", "P 2"])

    def test_lift_marks_every_board_raised_before_p3_leaves(self) -> None:
        r, seen = self.rig, []
        self.w.udp()
        self.w.ready()
        real = r._transmit
        with mock.patch.object(r, "_transmit", lambda link, payload, *a: (
                seen.append((payload.decode(), dict(r.down_at))), real(link, payload, *a))[1]):
            r.power_command("lift")
        self.assertEqual(seen, [(f"{LIFT_G}\rP3\r", UNKNOWN)])
        self.assertEqual(set(r.lifted_by.values()), {r.link.session_id})

    def test_lift_park_cycle_reaches_the_floor(self) -> None:
        r = self.rig
        self.w.udp()
        self.w.ready()
        self.w.lift()
        self.assertTrue(all(60000 < p < 80000 for p in self.w.cluster.all_positions().values()))
        r.power_command("park")
        s = r.get_snapshot()
        self.assertEqual((s["power_state"], s["live_rig_down"]), ("PARKING", False))
        self.assertGreater(s["axes_u16"][0], 30000)
        self.assertGreater(s["rig_down_remaining_s"], 10)
        self.w.run(6)
        self.assertTrue(0 < r.get_snapshot()["axes_u16"][0] < 20000)
        self.w.run(6)
        s = r.get_snapshot()
        self.assertEqual((s["power_state"], s["live_rig_down"], s["axes_u16"], s["rig_down_remaining_s"]),
                         ("PARKED", True, [0] * 6, 0.0))

    def test_failed_lift_restores_height_only_when_nothing_went_out(self) -> None:
        r = self.rig
        self.w.udp()
        self.w.ready()
        before = self.height_state()
        with self.failing_tx("P3"):
            self.refuses(RuntimeError, r.power_command, "lift")
        self.assertEqual((r.power_state, self.height_state()), ("PARKED", before))
        self.w.cdc()
        r.set_safety(armed=True)
        with self.failing_tx("P 3"):  # G went out, so P 3 may have too
            self.refuses(RuntimeError, r.power_command, "lift")
        self.assertEqual((r.power_state, r.live_rig_down_at), ("ESTOPPED", math.inf))

    def test_only_a_proven_link_may_start_the_timer(self) -> None:
        r = self.rig
        self.w.udp()
        self.w.ready()
        self.w.lift()
        self.w.cdc()  # Auto-parks over UDP, then talks to board 120 only
        self.assertEqual(r.link.verified_boards, {120})
        r.power_command("estop")
        self.assertEqual(r.down_at[120], math.inf)
        self.w.udp()
        r.power_command("park")
        self.w.run(90, 2.0)
        self.assertEqual((r.live_rig_down_at, r.power_state), (math.inf, "ESTOPPED"))
        r.console("c8")
        self.assertEqual(r.link.verified_boards, set(BOARD_SERIALS))
        r.power_command("park")
        self.w.run(12)
        self.assertTrue(r.live_rig_down)

    def test_lift_above_center_names_the_firmware_sign_bug(self) -> None:
        self.w.udp()
        self.w.ready()
        self.w.lift()
        self.refuses(PermissionError, self.rig.power_command, "lift", has="0x08010364")

    def test_lifting_a_raised_rig_again_does_not_prove_the_link(self) -> None:
        r = self.rig
        self.w.udp()
        with r.lock:
            r._mark_lifting_locked(r.link)
        self.assertEqual(set(r.lifted_by.values()), {None})
        r.power_command("park")
        self.assertEqual(r.live_rig_down_at, math.inf)

    def test_a_stop_leaves_boards_that_are_down_alone(self) -> None:
        r = self.rig
        self.w.cdc()
        r.down_at = {120: self.w.clock() + 5, 121: 0.0, 122: math.inf}
        r.power_command("estop")
        self.assertEqual(r.down_at, {120: math.inf, 121: 0.0, 122: math.inf})

    def test_udp_estop_restarts_the_timer_only_for_proven_boards(self) -> None:
        r = self.rig
        self.w.udp()
        r.link.verified_boards = {121}
        r.lifted_by = {120: r.link.session_id, 121: None, 122: None}
        r.power_command("estop")
        self.assertEqual({b for b, d in r.down_at.items() if math.isfinite(d)}, {120, 121})

    def test_failed_park_changes_nothing_but_disarms(self) -> None:
        r = self.rig
        self.w.udp()
        self.w.ready()
        before = self.height_state()
        with self.failing_tx("P2"):
            self.refuses(server.CriticalStopFailure, r.power_command, "park")
        self.assertEqual((r.power_state, self.height_state(), r.axis_override, r.armed), ("PARKED", before, False, False))

    def test_lifting_never_becomes_lifted_while_disarmed(self) -> None:
        r = self.rig
        self.w.udp()
        self.w.ready()
        r.power_command("lift")
        with self.failing_tx("P2"):
            self.refuses(server.CriticalStopFailure, r.power_command, "park")
        self.assertEqual((r.power_state, r.armed), ("LIFTING", False))
        self.w.run(12)
        self.assertEqual((r.power_state, r.live_rig_down_at), ("PAUSED", math.inf))

    def test_unidentified_usb_board_is_tracked_and_then_forgotten(self) -> None:
        r = self.rig
        self.w.mute = True
        self.w.cdc()
        token = r.link.cdc_token
        self.w.ready()
        self.w.lift()
        self.assertEqual((r.down_at[token], r.lifted_by[token]), (math.inf, r.link.session_id))
        r.power_command("park")
        self.w.run(12)
        self.assertEqual((set(r.down_at), r.power_state, r.live_rig_down), (set(BOARD_SERIALS), "PARKED", True))


class TestSimulationIsolation(SimCase):
    def test_simulation_never_touches_physical_state(self) -> None:
        r, before = self.rig, self.height_state()
        for action in ("lift", "pause", "resume", "park", "lift", "estop", "park"):
            r.power_command(action)
            self.assertEqual(self.height_state(), before, action)
        self.assertEqual(r.console("c8"), ["D1 T999 0 35700666019926"])
        r.console("C 8 0")
        self.assertEqual((self.height_state(), r.link.verified_boards), (before, set()))

    def test_simulated_park_cannot_unlock_a_lifted_rig(self) -> None:
        r = self.rig
        self.w.udp()
        self.w.ready()
        self.w.lift()
        with self.failing_tx("P2"):
            self.refuses(server.CriticalStopFailure, r.configure_transport, "sim")
        r.configure_transport("sim")
        self.assertEqual(r.power_state, "ESTOPPED", "The real rig is still up, so the badge may not say PARKED")
        r.power_command("park")
        r.console("c8")
        self.w.run(90, 2.0)
        self.assertEqual((r.down_at, r.link.verified_boards), (UNKNOWN, set()))


class TestConfirmParked(SimCase):
    def setUp(self) -> None:
        super().setUp()
        self.http = HttpFront(self.rig)
        self.addCleanup(self.http.close)

    def confirm(self, **extra: Any) -> int:
        return self.http.post("/api/safety", {"confirm_parked": True, **extra})[0]

    def assert_refused(self, state: str) -> None:
        self.assertEqual(self.rig.power_state, state)
        before = self.height_state()
        self.assertEqual(self.confirm(), 403, state)
        self.assertEqual((self.height_state(), self.rig.power_state), (before, state))

    def test_allowlist_across_every_power_state(self) -> None:
        r = self.rig
        self.w.udp()
        self.assertEqual(self.http.post("/api/safety", {"confirm_parked": True}, include_token=False)[0], 403)
        self.assertEqual(self.confirm(armed=True), 403)
        self.assertFalse(r.armed)
        r.set_safety(armed=True)
        self.assert_refused("ESTOPPED")
        r.set_safety(armed=False)
        with mock.patch.object(r, "_estops_running", 1):
            self.assert_refused("ESTOPPED")
        self.assertTrue(r.startup_park_assumed)

        self.assertEqual(self.confirm(), 200, "ESTOPPED at an unknown height, with the operator looking at it")
        self.assertEqual(self.height_state()[:2], (dict.fromkeys(BOARD_SERIALS, 0.0), False))
        self.assertEqual(self.rig.power_state, "PARKED")
        self.assertEqual(self.confirm(), 200, "PARKED")

        r.set_safety(armed=True)
        r.power_command("lift")
        with mock.patch.object(r, "armed", False), mock.patch.object(r, "_worker", mock.Mock()), r.lock:
            self.refuses(PermissionError, r._confirm_parked_locked, has="LIFTING")
        self.w.run(10.5)
        r.set_safety(armed=False)
        self.assert_refused("PAUSED")
        with mock.patch.object(r, "power_state", "LIFTED"), r.lock:
            self.refuses(PermissionError, r._confirm_parked_locked, has="LIFTED")
        r.power_command("park")
        self.assert_refused("PARKING")
        r.power_command("estop")
        self.assert_refused("ESTOPPED")  # The E-STOP's own P2 descent is still running
        self.w.run(12)
        self.assertEqual(self.confirm(), 200)

    def test_confirm_in_simulation_unlocks_calibration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_py = Path(tmp) / "python"
            fake_py.write_text("#!/bin/sh\nexit 0\n")
            fake_py.chmod(0o755)
            body = {"board": "56", "axis": "axis0", "confirmed_safe": True}
            with mock.patch.object(server, "LEGACY_PY", fake_py):
                self.assertEqual(self.http.post("/api/safety", {"detached_bench_mode": True})[0], 200)
                status, res = self.http.post("/api/calibration/run", body)
                self.assertEqual((status, "Confirm Rig Parked" in res["error"]), (403, True), res)
                self.rig.power_command("park")
                self.assertEqual(self.http.post("/api/calibration/run", body)[0], 403, "A simulated Park proves nothing")
                self.assertEqual(self.confirm(), 200)
                self.assertEqual(self.http.post("/api/calibration/run", body)[0], 200)
                self.w.wait_until(lambda: not self.rig.cal_status["running"], "the calibration to end")


class TestCrushTracking(SimCase):
    def test_c8_moves_an_unidentified_freeze_to_its_board(self) -> None:
        r = self.rig
        self.w.mute = True
        self.w.cdc()
        self.w.ready()
        self.w.lift()
        r.power_command("pause")
        token, session = r.link.cdc_token, r.link.session_id
        self.assertEqual(r.crushed_by, {token: {session}})
        self.w.mute = False
        r.console("c8")
        self.assertEqual((r.crushed_by, r.down_at[120], r.lifted_by[120]), ({120: {session}}, math.inf, session))
        self.assertNotIn(token, r.down_at)

    def test_g_clears_only_what_its_link_is_known_to_reach(self) -> None:
        r = self.rig
        self.w.udp()
        link, token = r.link, ("cdc", 77)
        r.crushed_by = {120: {5}, 121: {link.session_id}, 122: {5, link.session_id}, token: {77}}
        r.lifted_by = dict.fromkeys(BOARD_SERIALS, link.session_id)
        for verified, left in ((set(), {120: {5}, 122: {5}, token: {77}}), ({120}, {122: {5}, token: {77}}), (set(BOARD_SERIALS), {})):
            link.verified_boards = verified
            r._send_tuning()
            self.assertEqual(r.crushed_by, left)

    def test_uncleared_crush_sends_g_and_waits_out_the_crawl(self) -> None:
        r = self.rig
        self.w.udp()
        self.w.ready()
        self.w.lift()
        r.crushed_by = {120: {999}}
        self.w.lines(clear=True)
        r.power_command("park")
        self.assertEqual(self.w.lines(), [LIFT_G, "P2", "P2", "P2"])
        self.assertAlmostEqual(r.live_rig_down_at - self.w.clock(), 80.0, delta=0.5)

    def test_uncleared_crush_makes_a_lift_wait_out_the_crawl(self) -> None:
        r = self.rig
        self.w.cdc()
        self.w.ready()
        r.crushed_by = {121: {999}}
        r.power_command("lift")
        self.assertAlmostEqual(r.lift_ready_at - self.w.clock(), server.LIFT_CRAWL_S, delta=0.5)

    def test_udp_estop_restores_a_crushed_board_before_it_parks(self) -> None:
        r = self.rig
        self.w.udp()
        r.console("c8")
        r.crushed_by = {120: {999}}
        self.w.lines(clear=True)
        r.power_command("estop")
        self.assertEqual((self.w.lines(), r.crushed_by), ([LIFT_G, *["P2"] * 5], {}))

    def test_a_crushed_descent_is_never_called_down_early(self) -> None:
        """G is lost, so the boards crawl. The 80 s timer has to outlast the real descent."""
        r = self.rig
        self.w.cdc()
        self.w.ready()
        self.w.lift()
        r.power_command("pause")
        self.w.run(1)
        with self.failing_tx("G 0"):
            r.power_command("park")
        self.w.run(20)
        self.assertGreater(self.w.cluster.all_positions()[1], 250.0, "The simulated board should still be crawling")
        self.w.run(65)
        self.assertTrue(r.live_rig_down)

    def test_failed_g_never_costs_an_estop_frame(self) -> None:
        r = self.rig
        self.w.udp()
        r.crushed_by = {120: {999}}
        self.w.lines(clear=True)
        with self.failing_tx("G 0"):
            self.assertEqual(r.power_command("estop")["tx_sent"], 5)
        self.assertEqual((self.w.lines(), r.crushed_by), (["P2"] * 5, {120: {999}}))

    def test_resume_right_after_a_freeze_moves_at_full_speed(self) -> None:
        r = self.rig
        self.w.cdc()
        self.w.ready()
        self.w.lift()
        r.power_command("pause")
        r.power_command("resume")
        self.assertEqual((r.power_state, r.crushed_by), ("LIFTED", {}))
        self.w.run(0.3, 0.02)
        axis = self.w.cluster.boards[120].axes[0]
        self.assertGreater(axis.vel_limit, 200000)
        start = axis.pos
        r.set_pose({"heave": 60.0}, None, None)
        self.w.run(1.5, 0.02)
        self.assertGreater(axis.pos, start + 3000)

    def test_bench_move_marks_the_overwritten_vel_limit(self) -> None:
        r = self.rig
        self.w.cdc()
        self.w.ready()
        r.set_safety(detached_bench_mode=True)
        r.bench_move(0, 200, 1000)
        self.assertEqual(r.crushed_by, {120: {r.link.session_id}})

    def test_restart_after_pre_restart_crush_restores_vel_limit_before_park(self) -> None:
        """A freshly restarted controller must assume boards may have crushed vel_limit until c8+G or confirm_parked."""
        # Simulate boards left lifted and crushed by a prior server process before restart
        for b in self.w.cluster.boards.values():
            b.feed(b"G 0 100 40 50 50 0 100\rP 3\r")
        self.w.run(10.0)
        for b in self.w.cluster.boards.values():
            b.feed(b"P 1\r")
        self.w.run(0.2)
        self.assertLess(self.w.cluster.boards[120].axes[0].vel_limit, 2000.0)
        for bid in self.w._taken_in:
            self.w._taken_in[bid] = self.w._expected[bid]
        r = self.rig
        self.w.udp()
        r.console("c8")
        r.power_command("park")
        self.w.run(12.0)
        self.assertTrue(r.live_rig_down)
        self.assertEqual(r.crushed_by, {})
        self.assertTrue(all(p <= 250.0 for p in self.w.cluster.all_positions().values()))
        r.set_safety(armed=True)
        r.power_command("lift")
        self.w.run(10.5)
        self.assertEqual([v for v in self.w.cluster.violations() if v.kind == "runaway_up_violation"], [])

    def test_g_within_p1_decay_window_does_not_clear_crush(self) -> None:
        r = self.rig
        self.w.cdc()
        self.w.ready()
        self.w.lift()
        r.power_command("pause")
        self.w.run(0.01)  # Still inside 57.6 ms P 1 decay window
        r._send_tuning()
        self.assertIn(120, r.crushed_by)
        # Parking immediately inside the P 1 decay window waits out P1_DECAY_S, restores vel_limit, and finishes in 11.5 s
        r.power_command("park")
        self.assertEqual(r.crushed_by, {})
        self.w.run(12.0)
        self.assertTrue(r.live_rig_down)

    def test_estop_preempts_tactile_tx_and_console_tactile_mutation(self) -> None:
        r = self.rig
        real_tactile_lines = server.tactile_lines

        def estop_before_send_tactile(tactile: dict[str, Any]) -> list[str]:
            lines = real_tactile_lines(tactile)
            r.power_command("estop")
            return lines

        # UDP: E-STOP lands after apply_tactile releases self.lock and before _send_tactile runs
        self.w.udp()
        self.w.ready()
        self.w.lift()
        self.w.lines(clear=True)
        with mock.patch.object(server, "tactile_lines", side_effect=estop_before_send_tactile):
            self.refuses(PermissionError, r.apply_tactile, {"rpm": 6000})
        self.assertEqual(r.tactile["rpm"], 0)
        self.assertFalse(any(ln.startswith("T 48") for ln in self.w.lines()))

        # CDC: same gap with Disarm bumping _tx_epoch (not _stop_epoch)
        self.w.run(12.0)
        self.w.cdc()
        self.w.ready()
        self.w.lift()
        self.w.lines(clear=True)

        def disarm_before_send_tactile(tactile: dict[str, Any]) -> list[str]:
            lines = real_tactile_lines(tactile)
            with r.lock:
                r._tx_epoch += 1
            return lines

        with mock.patch.object(server, "tactile_lines", side_effect=disarm_before_send_tactile):
            self.refuses(RuntimeError, r.apply_tactile, {"rpm": 6000})
        self.assertEqual(r.tactile["rpm"], 0)
        self.assertFalse(any(ln.startswith("T 48") for ln in self.w.lines()))

        # Console tactile: E-STOP lands after TX before self.tactile assignment
        r.power_command("park")
        self.w.run(12.0)
        r.set_safety(detached_bench_mode=True)
        real_console_send = r._send_console_line

        def estop_after_console_send(line: str, epoch: int) -> list[str]:
            replies = real_console_send(line, epoch)
            r.power_command("estop")
            return replies

        with mock.patch.object(r, "_send_console_line", side_effect=estop_after_console_send):
            self.refuses(PermissionError, r.console, "T 48 9000")
        self.assertEqual(r.tactile["rpm"], 0)


class _SpoofedSocket:
    """The rig's UDP socket, except that every reply seems to come from another host."""

    def __init__(self, real: socket.socket, source_ip: str) -> None:
        self._real, self._source_ip = real, source_ip

    def recvfrom(self, size: int) -> tuple[bytes, tuple[str, int]]:
        data, addr = self._real.recvfrom(size)
        return data, (self._source_ip, addr[1])

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class TestBoardIdentity(SimCase):
    def note(self, link: server.LinkSession, board: int, ip: str) -> bool:
        with self.rig.lock:
            return self.rig._note_board_serial(link, BOARD_SERIALS[board], ip)

    def spoof_replies(self, *lines: str) -> None:
        port = self.rig.udp_sock.getsockname()[1]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            for line in lines:
                s.sendto(f"{line}\r\n".encode(), ("127.0.0.1", port))
        self.assertTrue(select.select([self.rig.udp_sock], [], [], 1.0)[0])
        time.sleep(0.02)

    def test_every_open_is_a_fresh_unproven_session(self) -> None:
        r = self.rig
        self.w.udp()
        r.console("c8")
        first = r.link
        self.assertEqual(first.verified_boards, set(BOARD_SERIALS))
        self.w.udp()
        self.assertNotEqual(r.link.session_id, first.session_id)
        self.assertEqual((r.link.verified_boards, r.link.c8_sent), (set(), False))
        self.w.lines(clear=True)
        self.w.cdc()
        self.assertEqual((self.w.lines(), r.link.verified_boards), (["c8"], {120}))

    def test_unsolicited_serials_are_logged_but_prove_nothing(self) -> None:
        r = self.rig
        self.w.udp(dead=True)
        self.spoof_replies(*(f"D1 T999 0 {sn}" for sn in BOARD_SERIALS.values()))
        r.console("C 7 0")
        self.assertEqual((r.link.verified_boards, r.last_parsed["boards"]), (set(), {}))
        self.assertTrue(any("T999" in e["data"] for e in r.wire_log if e["dir"] == "RX"))
        r.power_command("park")
        self.assertEqual(r.live_rig_down_at, math.inf)

    def test_serials_from_another_host_prove_nothing(self) -> None:
        r = self.rig
        self.w.udp()
        real = r.udp_sock
        r.udp_sock = _SpoofedSocket(real, "127.0.0.9")
        self.assertEqual(len(r.console("c8")), 3, "The replies are still shown")
        self.assertEqual((r.link.c8_sent, r.link.verified_boards, r.last_parsed["boards"]), (True, set(), {}))
        r.udp_sock = real
        r.console("c8")
        self.assertEqual(r.link.verified_boards, set(BOARD_SERIALS))

    def test_one_usb_port_reaches_one_board(self) -> None:
        self.w.cdc()
        self.assertFalse(self.note(self.rig.link, 121, ""))
        self.assertEqual(self.rig.link.verified_boards, {120})

    def test_who_may_answer_a_c8(self) -> None:
        lan = ipaddress.IPv4Network("192.168.1.0/24")
        direct = server.LinkSession(9, "udp", target_ip="192.168.1.7")
        self.assertFalse(self.note(direct, 120, "192.168.1.7"), "c8 was never sent")
        direct.c8_sent = True
        self.assertFalse(self.note(direct, 120, "192.168.1.8"))
        self.assertTrue(self.note(direct, 120, "192.168.1.7"))
        for target in ("255.255.255.255", "192.168.1.255"):
            link = server.LinkSession(9, "udp", target_ip=target, nic_network=lan, c8_sent=True)
            self.assertFalse(self.note(link, 120, "10.0.0.7"), "off subnet")
            self.assertTrue(self.note(link, 120, "192.168.1.7") and self.note(link, 121, "192.168.1.7"))
            self.assertFalse(self.note(link, 122, "192.168.1.9"), "a second host answered")
            self.assertEqual(link.verified_boards, set())
            self.assertFalse(self.note(link, 122, "192.168.1.7"), "the link stays distrusted")
        blind = server.LinkSession(9, "udp", target_ip="255.255.255.255", c8_sent=True)
        self.assertFalse(self.note(blind, 120, "192.168.1.7"), "unknown subnet")

    def test_late_replies_are_filed_under_their_board(self) -> None:
        r = self.rig
        self.w.udp(dead=True)
        r.console("c8")
        r.console("C 8 1")
        self.spoof_replies(f"D1 T999 0 {BOARD_SERIALS[121]}", config_reply(122), "D1 T1000 0 1 21.5 nan inf 31.0 5 6")
        r.console("C 8 1")
        boards = r.last_parsed["boards"]
        self.assertEqual(boards["121"]["serial"]["serial_dec"], BOARD_SERIALS[121])
        self.assertEqual(boards["122"]["1"]["config_dump"]["drive_id"], 122)
        self.assertEqual((r.last_parsed["status"]["ibus_total_a"], r.last_parsed["status"]["iq_a"]), (None, None))

    def test_large_rx_backlog_drains_before_c8(self) -> None:
        r = self.rig
        self.w.udp()
        self.spoof_replies(*(["D1 T1010 0 0 0 0 0 0"] * 150))
        r._drain_rx(r.link)
        self.assertIsNone(r._read_rx(r.link))
        r.console("c8")
        self.assertEqual(r.link.verified_boards, set(BOARD_SERIALS))

    def test_non_serial_reply_from_second_host_distrusts_broadcast_link_once(self) -> None:
        r = self.rig
        self.w.udp()
        lan = ipaddress.IPv4Network("192.168.1.0/24")
        link = server.LinkSession(9, "udp", target_ip="255.255.255.255", nic_network=lan, c8_sent=True)
        with r.lock:
            r.link = link
            self.assertTrue(r._note_board_serial(link, BOARD_SERIALS[120], "192.168.1.7"))
            r.down_at[120] = self.w.clock() + 10.0
        r._handle_reply(link, config_reply(120), "192.168.1.9")
        r._handle_reply(link, config_reply(120), "192.168.1.9")
        self.assertEqual(link.verified_boards, set())
        self.assertEqual(r.down_at[120], math.inf)
        errs = [e for e in r.wire_log if e["dir"] == "ERR" and "more than one IP" in e["data"]]
        self.assertEqual(len(errs), 1)

    def test_all_three_boards_are_heard_and_filed(self) -> None:
        r = self.rig
        self.w.udp()
        self.assertEqual(len(r.console("c8")), 3)
        self.assertEqual(len(r.console("C 8 1")), 3)
        self.assertEqual({b: set(v) for b, v in r.last_parsed["boards"].items()},
                         {str(b): {"serial", "1"} for b in BOARD_SERIALS})
        self.w.cdc()
        self.assertEqual(len(r.console("C 7 0")), 1)
        self.assertIn("status", r.last_parsed["boards"]["cdc"]["0"])

    def test_config_warnings_name_the_wrong_field(self) -> None:
        good = config_reply(122).split()
        self.assertEqual(server.parse_insecta_reply(" ".join(good))["warnings"], [])
        for idx, key in ((3, "pole_pairs"), (4, "cpr"), (5, "use_index"), (7, "ov_trip_v"), (8, "pitch_mm"), (9, "current_peak_a"),
                         (13, "encoder_pre_calibrated"), (14, "motor_pre_calibrated"), (15, "drive_id"), (16, "stroke_mm")):
            bad = [*good[:idx], "0" if idx in (5, 13, 14) else "9", *good[idx + 1:]]
            warnings = server.parse_insecta_reply(" ".join(bad))["warnings"]
            self.assertEqual([w.split("=")[0] for w in warnings], [key])

    def test_no_hardware_flag_stops_every_opener(self) -> None:
        r = self.rig
        r._serial_factory = None
        with mock.patch.object(server.os, "open", side_effect=AssertionError("device opened")), \
                mock.patch.object(server.subprocess, "Popen", side_effect=AssertionError("process started")), \
                mock.patch.object(server.Path, "exists", return_value=True):
            self.refuses(PermissionError, r.configure_transport, "cdc", cdc_port="/dev/cu.usbmodem1", has="INSECTA_NO_HARDWARE")
            for port in ("/dev/cu.Bluetooth", "/dev/tty.usbmodem1", "/etc/passwd", "/dev/cu.usbmodem1/../../x"):
                self.refuses(ValueError, r.configure_transport, "cdc", cdc_port=port)
            r._allow_test_cdc = False
            self.refuses(ValueError, r.configure_transport, "cdc", cdc_port="/dev/ttys003")
            self.refuses(PermissionError, r.configure_transport, "udp", udp_ip="255.255.255.255", udp_bind_ip="0.0.0.0")
            self.refuses(PermissionError, r.start_spin_monitor, has="INSECTA_NO_HARDWARE")
            r.set_safety(confirm_parked=True)
            r.set_safety(detached_bench_mode=True)
            self.refuses(PermissionError, r.run_axis_calibration, "56", "axis0", False, True, has="INSECTA_NO_HARDWARE")
        self.assertFalse(r.spin_running or r.cal_status["running"])

    def test_failed_open_keeps_the_live_link(self) -> None:
        r = self.rig
        self.w.udp()
        self.w.ready()
        self.w.lift()
        link = r.link
        with mock.patch.object(r, "_serial_factory", side_effect=OSError("no device")):
            self.refuses(OSError, self.w.cdc)
        self.assertEqual((r.link, r.power_state, r.armed), (link, "LIFTED", True))


class _GateLock:
    """A lock that tells when somebody starts to wait for it."""

    def __init__(self) -> None:
        self.inner, self.waiting = threading.Lock(), threading.Event()

    def __enter__(self) -> None:
        self.waiting.set()
        self.inner.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.inner.release()


COMMANDS: dict[str, Callable[[server.RigController], Any]] = {
    **{a: lambda r, a=a: r.power_command(a) for a in ("park", "pause", "lift", "resume")},
    "arm": lambda r: r.set_safety(armed=True),
    "bench mode": lambda r: r.set_safety(detached_bench_mode=True),
    "confirm": lambda r: r.set_safety(confirm_parked=True),
    "tuning": lambda r: r.apply_tuning({"accel": 77}),
    "tactile": lambda r: r.apply_tactile({"rpm": 900}),
    "bench move": lambda r: r.bench_move(0, 100, 500),
    "query": lambda r: r.console("c8"),
    "console tactile": lambda r: r.console("E2 0.5"),
    "switch": lambda r: r.configure_transport("sim"),
    "calibration": lambda r: r.run_axis_calibration("56", "axis1", False, True),
}


class TestStopsOvertakeCommands(SimCase):
    def lifted_world(self, link: str) -> FirmwareWorld:
        w = FirmwareWorld()
        self.addCleanup(w.close)
        if link != "sim":
            getattr(w, link)()
            w.ready()
            w.rig.set_safety(detached_bench_mode=True)
        w.rig.power_command("lift")
        if link != "sim":
            w.run(10.5)
        return w

    @mock.patch.object(server, "LEGACY_PY", Path(tempfile.gettempdir()))  # Exists, but cannot be run
    def test_nothing_queued_behind_an_estop_or_shutdown_runs(self) -> None:
        for link in ("sim", "udp", "cdc"):
            for name, command in COMMANDS.items():
                if link == "sim" and name in ("tuning", "tactile"):
                    continue  # RAM only in simulation: they never queue
                for stop in ("E-STOP", "shutting down"):
                    with self.subTest(link=link, command=name, stop=stop):
                        self.assert_refused_after(self.lifted_world(link), command, stop)

    def assert_refused_after(self, w: FirmwareWorld, command: Callable[[server.RigController], Any], stop: str) -> None:
        r, errors = w.rig, []
        gate = r._command_lock = _GateLock()  # type: ignore[assignment]

        def queued() -> None:
            try:
                command(r)
            except PermissionError as exc:
                errors.append(str(exc))
        with gate:
            gate.waiting.clear()
            worker = threading.Thread(target=queued, daemon=True)
            worker.start()
            self.assertTrue(gate.waiting.wait(2.0))
            if stop == "E-STOP":
                r.power_command("estop")
            else:
                r._stop_event.set()
                r._worker.join(1.0)
            before = (r.power_state, r.armed, r.detached_bench_mode, dict(r.tuning), dict(r.tactile), r.transport, r.down_at)
            w.lines(clear=True)
        worker.join(3.0)
        after = (r.power_state, r.armed, r.detached_bench_mode, dict(r.tuning), dict(r.tactile), r.transport, r.down_at)
        self.assertEqual([stop in e for e in errors], [True], errors)
        self.assertEqual((after, w.lines()), (before, []))

    def test_nothing_queued_behind_a_disarm_moves_the_rig(self) -> None:
        for name in ("park", "pause", "lift", "resume", "tuning", "bench move", "console tactile"):
            with self.subTest(command=name):
                w = self.lifted_world("cdc")
                r = w.rig
                gate = r._command_lock = _GateLock()  # type: ignore[assignment]
                with ThreadPoolExecutor(1) as pool:
                    with gate:
                        gate.waiting.clear()
                        queued = pool.submit(COMMANDS[name], r)
                        self.assertTrue(gate.waiting.wait(2.0))
                        r._apply_safety(False, None, None)
                        w.lines(clear=True)
                    if name == "park":
                        self.assertIsNone(queued.exception(3.0), "Lowering the rig never needs it armed")
                        continue
                    self.assertIsInstance(queued.exception(3.0), PermissionError)
                self.assertEqual(w.lines(), [])

    def test_a_park_waiting_for_a_frame_gives_up_at_the_estop(self) -> None:
        w = self.lifted_world("udp")
        with ThreadPoolExecutor(1) as pool, w.rig._a_tx_lock:
            park = pool.submit(w.rig.power_command, "park")
            w.wait_until(w.rig._command_lock.locked, "the park to start")
            w.rig.power_command("estop")
            self.assertIn("E-STOP came first", str(park.exception(2.0)))

    def test_estop_on_every_frame_of_every_command(self) -> None:
        cases = [("lift", "udp"), ("lift", "cdc"), ("park", "udp"), ("park", "cdc"), ("pause", "cdc"), ("resume", "udp"),
                 ("resume", "cdc"), ("tuning", "udp"), ("tactile", "udp"), ("tactile", "cdc"), ("query", "cdc"), ("switch", "udp"), ("switch", "cdc")]
        for name, link in cases:
            landed = 0
            for frame, sent_first in itertools.product(range(5), (False, True)):
                with self.subTest(command=name, link=link, frame=frame, sent_first=sent_first):
                    landed += self.overtake(name, link, frame, sent_first)
            self.assertGreater(landed, 0, f"No E-STOP ever landed inside {name}")

    def overtake(self, name: str, link: str, frame: int, sent_first: bool) -> bool:
        """Land an E-STOP just before or just after the given frame. Returns False when the command sent fewer frames."""
        w = self.lifted_world(link)
        r = w.rig
        if name == "lift":
            r.power_command("park")
            w.run(12)
        elif name == "resume":
            r.power_command("pause")
        me, real, calls, late = threading.current_thread(), r._transmit, [], []
        stops: list[threading.Thread] = []

        def transmit(*args: Any) -> bool:
            mine = threading.current_thread() is me
            calls.extend([args[1]] * mine)
            hit = mine and not stops and len(calls) == frame + 1
            ok = hit and sent_first and real(*args)
            if hit:
                stops.append(threading.Thread(target=r.power_command, args=("estop",), daemon=True))
                stops[0].start()
                w.wait_until(lambda: r.power_state == "ESTOPPED", "the E-STOP")
            if ok:
                return True
            ok = real(*args)
            late.extend([args[1]] * (ok and mine and bool(stops)))
            return ok
        tuning, tactile = dict(r.tuning), dict(r.tactile)
        r._transmit = transmit
        try:
            COMMANDS[name](r)
            outcome = "finished"
        except (PermissionError, RuntimeError) as exc:
            outcome = str(exc)
        if not stops:
            return False
        stops[0].join(3.0)
        w.check()
        self.assertEqual(late, [], "It went on after the E-STOP")
        self.assertRegex(outcome, "E-STOP came first|superseded" + "|finished" * sent_first)
        self.assertEqual((r.power_state, r.armed, r.transport), ("ESTOPPED", False, link))
        self.assertEqual((r.tuning, r.tactile), (tuning, tactile))
        if link == "cdc":
            self.assertIn(120, r.crushed_by)
            self.assertTrue(name == "lift" or r.live_rig_down_at == math.inf)
        return True

    def test_first_stop_frame_beats_a_waiting_query(self) -> None:
        r = self.rig
        for open_link, stop in ((self.w.udp, "P2"), (self.w.cdc, "P 1")):
            open_link()
            self.w.mute = True
            delays = []
            for _ in range(9):
                query = threading.Thread(target=r.console, args=("C 7 0",), daemon=True)
                self.w.lines(clear=True)
                query.start()
                self.w.wait_until(lambda: "C 7 0" in self.w.lines(), "the query to go out")
                self.assertTrue(r._command_lock.locked(), "The query must still be waiting for its reply")
                started = time.monotonic()
                r.power_command("estop")
                delays.append(next(f.real_s for f in self.w.sent if f.text.startswith(stop)) - started)
                query.join(1.0)
            self.w.mute = False
            with self.subTest(stop=stop):
                self.assertLess(sorted(delays)[4], 0.050, delays)
                self.assertLess(max(delays), server.REPLY_WAIT_S / 2, "A stop may never sit out a reply wait")

    def test_estop_on_a_stalled_usb_port_fails_loudly_and_soon(self) -> None:
        r = self.rig
        board, host = socket.socketpair()
        self.addCleanup(board.close)
        self.addCleanup(host.close)
        host.setblocking(False)
        with mock.patch.object(r, "_serial_factory", lambda _port: DupStream(host.fileno())):
            self.w._expected[120] = -10**6  # Nobody reads this port
            self.w.cdc()
            with self.assertRaises(BlockingIOError):
                while True:
                    host.send(b"\r" * 4096)
            with ThreadPoolExecutor(1) as pool:
                query = pool.submit(r.console, "c8")
                self.w.wait_until(r._command_lock.locked, "the query to start")
                started = time.monotonic()
                self.refuses(server.CriticalStopFailure, r.power_command, "estop")
                self.assertLess(time.monotonic() - started, 4 * server.CDC_WRITE_TIMEOUT_S)
                self.assertIsInstance(query.exception(2.0), (PermissionError, RuntimeError))

    def test_locks_are_always_taken_in_the_documented_order(self) -> None:
        order = ["_command_lock", "_estop_tx_lock", "_a_tx_lock", "_io_lock", "lock", "_proc_lock"]
        r, held, inverted, crashes = self.rig, threading.local(), set(), []

        class Spy:
            def __init__(self, name: str, inner: Any) -> None:
                self.name, self.inner = name, inner

            def acquire(self, *args: Any, **kwargs: Any) -> bool:
                ok = self.inner.acquire(*args, **kwargs)
                stack = held.__dict__.setdefault("stack", [])
                if ok:
                    if self.name not in stack:
                        inverted.update((h, self.name) for h in stack if order.index(h) > order.index(self.name))
                    stack.append(self.name)
                return ok

            def release(self) -> None:
                held.stack.remove(self.name)
                self.inner.release()

            def __enter__(self) -> bool:
                return self.acquire()

            def __exit__(self, *_exc: object) -> None:
                self.release()

        for name in order:
            setattr(r, name, Spy(name, getattr(r, name)))

        def hammer(ops: tuple[Callable[[], Any], ...]) -> None:
            for op in ops * 5:
                try:
                    op()
                except (PermissionError, ValueError, RuntimeError):
                    pass
                except Exception as exc:
                    crashes.append(repr(exc))
        jobs = (
            (self.w.udp, self.w.cdc, lambda: r.configure_transport("sim")),
            tuple(lambda n=n: COMMANDS[n](r) for n in ("confirm", "arm", "lift", "tactile", "park")),
            (lambda: r.start_proxy(allocate_free_udp_port(), False, 0.5), r.stop_proxy),
            (lambda: r.power_command("estop"), r.get_snapshot, lambda: r.console("c8")),
        )
        workers = [threading.Thread(target=hammer, args=(ops,), daemon=True) for ops in jobs]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(20.0)
        self.assertFalse(any(worker.is_alive() for worker in workers), "Deadlock")
        self.assertEqual((inverted, crashes), (set(), []))


class TestConsoleFirewall(SimCase):
    CANONICAL = re.compile(
        r"c8|C [78] [01]|G 0 100( \d{1,3}){5}|T 48 \d{1,5} 0 0 0|E2 [01]\.\d{3}|T 100( -?[0-4]\.\d{3}){4}"
        r"|x [01] \d{1,5}\.\d \d{1,4}\.\d")

    def bench(self, link: str = "cdc") -> None:
        getattr(self.w, link)()
        self.w.ready()
        self.rig.set_safety(detached_bench_mode=True)
        self.w.lines(clear=True)

    def typed(self, text: str) -> list[str]:
        self.w.lines(clear=True)
        self.rig.console(text)
        return self.w.lines()

    def test_split_wire_lines_matches_the_firmware(self) -> None:
        xor = ord("P") ^ ord(" ") ^ ord("2")
        self.assertEqual(server.split_wire_lines(f"A 1 2!P3\r\nc8;note\nP 2*{xor}\rP 3*1\r;x\r  "), ["A 1 2", "P3", "c8", "P 2"])

    def test_accepted_commands_go_out_in_canonical_form(self) -> None:
        self.bench()
        table = {
            "c8": "c8", "  C   8  1 ": "C 8 1", "C 7 0;hi": "C 7 0", "T 48 900": "T 48 900 0 0 0", "T 48 900 0 0.0 0": "T 48 900 0 0 0",
            "E2 0.5": "E2 0.500", "E2 7": "E2 1.000", "T 100 1 -4 0 4": "T 100 1.000 -4.000 0.000 4.000",
            "T 100 9 -9 0 0": "T 100 4.000 -4.000 0.000 0.000", "x 0 200 1000": "x 0 200.0 1000.0", "x 1 99999 99999": "x 1 40000.0 3000.0",
            "G 0 100 30 50 50 0 90": "G 0 100 30 50 50 0 90",
        }
        for text, wire in table.items():
            with self.subTest(text=text):
                self.assertEqual(self.typed(text), [wire])
                self.assertEqual(self.typed(wire), [wire], "The canonical form must be stable")
                self.assertRegex(wire, rf"^(?:{self.CANONICAL.pattern})$")
        self.assertEqual((self.rig.tuning["travel"], self.rig.tuning["accel"]), (90, 30))
        self.assertEqual((self.rig.tactile["rpm"], self.rig.tactile["throttle"]), (900, 1.0))

    def test_refused_commands_never_reach_the_wire(self) -> None:
        self.bench()
        malformed = (
            "", ";c8", "c8\rP 3", "c8!P 3", "c8\nc8", "E2 0.5!P 3", "C 8 2", "C 8", "C 7 -1", "C 9 0", "c8 1", "C 7 0 0", "c8*1", "c8\x00", "\u00e9",
            "G 0 40 40 50 50 0 100", "G 1 100 40 50 50 0 100", "G0 0 100 40 50 50 0 100", "G 0 100 40 50 50 0 10", "G 0 100 40 50 50 0 nan",
            "G 0 100 40 50 50 0", "G 0 +100 40 50 50 0 100", "T 48 1 2 3 4", "T 47 1", "T 48 nan", "T 100 5 0 0", "T 100 nan 0 0 0", "E2 inf",
            "E1 1", "x0 100 500", "x 2 0 500", "x -1 0 500", "x 0 nan 500", "xx 0 1 500", "Q",
        )
        forbidden = ("P 3", "P3", "p 2", "A 1 5", "a 1 5", "C 1 0 4", "C 2", "C 3 0", "C 3 7", "C3 7", "C 4 0 1", "C 5", "C 6")
        for error, texts in ((ValueError, malformed), (PermissionError, forbidden), ((ValueError, PermissionError), ("C +3 7", "c 3 7"))):
            for text in texts:
                with self.subTest(text=text):
                    self.refuses(error, self.rig.console, text)
        self.assertEqual(self.w.lines(), [])

    def test_random_console_text_never_smuggles_anything(self) -> None:
        """Whatever is typed, only canonical lines go out, and none of them hurts the simulated firmware."""
        self.bench()
        rng = random.Random(48)
        tokens = ["G", "0", "100", "C", "8", "7", "3", "c8", "T", "48", "E2", "x", "P", "A", "1", "2", "0.5", "-4", "nan", "inf",
                  "40", "50", "+1", "1e3", "0x1", "*", ";", "!", "\r", "\n", "C3", "P3", "*67"]
        seeds = ["G 0 100 40 50 50 0 100", "C 8 0", "C 7 1", "T 48 900", "T 100 1 0 0 0", "E2 0.5", "x 0 100 500", "c8"]
        accepted = 0
        self.w.mute = True
        with mock.patch.object(server, "REPLY_WAIT_S", 0.0):
            for _ in range(1500):
                words = rng.choice(seeds).split() if rng.random() < 0.6 else rng.choices(tokens, k=rng.randint(1, 7))
                for _ in range(rng.randint(0, 2)):
                    words[rng.randrange(len(words))] = rng.choice(tokens)
                text = rng.choice((" ", " ", " ", "")).join(words)
                try:
                    lines = self.typed(text)
                except (ValueError, PermissionError):
                    lines = self.w.lines()
                    self.assertEqual(lines, [], f"{text!r} was refused, but something went out")
                    continue
                accepted += 1
                self.assertEqual([ln for ln in lines if not self.CANONICAL.fullmatch(ln)], [], repr(text))
                self.assertLessEqual(len(lines), 1, repr(text))
        self.w.check()
        self.assertGreater(accepted, 200)

    def test_x_never_goes_over_udp(self) -> None:
        self.bench("udp")
        self.refuses(PermissionError, self.rig.console, "x 0 1 500")
        self.refuses(PermissionError, self.rig.bench_move, 0, 1, 500)
        self.assertEqual(self.w.lines(), [])


class TestTuningAndTactile(SimCase):
    def test_tactile_goes_out_only_while_armed_and_lifted(self) -> None:
        r = self.rig
        for raw, clean in (([4, -4, 0, 0], [4.0, -4.0, 0.0, 0.0]), ([9, -9, 0, 0], [4.0, -4.0, 0.0, 0.0])):
            self.assertEqual(server.validate_tactile({"bumps": raw}), {"bumps": clean})
        for bad in ([0] * 3, [True, 0, 0, 0], ["nan", 0, 0, 0], 5):
            self.refuses(ValueError, server.validate_tactile, {"bumps": bad})
        self.w.udp()
        self.w.ready()
        self.w.lines(clear=True)
        self.assertFalse(r.apply_tactile({"rpm": 500}))
        self.assertEqual((self.w.lines(), r.tactile["rpm"]), ([], 500))
        self.w.lift()
        self.assertTrue(r.apply_tactile({"rpm": 600, "throttle": 0.5, "bumps": [1.0, 0.0, 0.0, -4.0]}))
        sent = [ln for ln in self.w.lines() if ln.startswith(("T", "E"))]
        self.assertEqual(sent, ["T 48 600 0 0 0", "E2 0.500", "T 100 1.000 0.000 0.000 -4.000"])
        self.w.settle_wire()
        self.assertEqual({(ax.sim_rpm, ax.throttle) for b in self.w.cluster.boards.values() for ax in b.axes}, {(600.0, 15.0)})
        with self.failing_tx("T 48"):
            self.refuses(RuntimeError, r.apply_tactile, {"rpm": 700})
        self.assertEqual(r.tactile["rpm"], 600)

    def test_tuning_is_stored_only_once_the_rig_has_it(self) -> None:
        r = self.rig
        self.w.udp()
        r.set_safety(confirm_parked=True)
        r.apply_tuning({"accel": 20, "travel": 70, "rpm_gain": 15})
        self.assertEqual(self.w.lines(), [], "Disarmed tuning stays in RAM")
        r.set_safety(armed=True)
        before = dict(r.tuning)
        with self.failing_tx("G 0"):
            self.refuses(RuntimeError, r.apply_tuning, {"accel": 90})
        self.assertEqual(r.tuning, before)
        self.w.lift()
        self.refuses(PermissionError, r.apply_tuning, {"accel": 50, "travel": 100})
        self.assertEqual(r.tuning, before)
        r.apply_tuning({"accel": 50, "travel": 70})
        self.assertEqual(r.tuning["accel"], 50)
        self.assertIn("G 0 100 50 50 50 15 70", self.w.lines())

    def test_pause_needs_a_moving_armed_usb_rig(self) -> None:
        r = self.rig
        self.w.udp()
        self.assertTrue(r.power_command("pause")["ok"])
        self.w.cdc()
        self.w.ready()
        self.refuses(ValueError, r.power_command, "pause")
        self.w.lift()
        with self.failing_tx("P 1"):
            self.assertNotIsInstance(self.refuses(RuntimeError, r.power_command, "pause"), server.CriticalStopFailure)
        self.assertEqual(r.power_state, "PAUSED")
        r.power_command("pause")
        r.set_safety(armed=False)
        self.refuses(PermissionError, r.power_command, "pause")


class TestFlyptProxyContracts(SimCase):
    FRAME = b"A 1 40000\rA 2 40000\rA 3 40000\rA 4 40000\rA 5 40000\rA 6 40000\r"

    def start(self, forward: bool = False, **kwargs: Any) -> None:
        self.port = allocate_free_udp_port()
        self.rig.start_proxy(self.port, forward, 1.0, **kwargs)
        self.sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(self.sender.close)

    def feed(self, *packets: bytes) -> list[str]:
        """Send datagrams one by one and return the rig lines each full round produced."""
        self.w.lines(clear=True)
        for packet in packets:
            seen = self.rig.proxy_packets + self.rig.proxy_dropped
            self.sender.sendto(packet, ("127.0.0.1", self.port))
            self.w.wait_until(lambda: self.rig.proxy_packets + self.rig.proxy_dropped > seen, "the proxy to read a packet")
            time.sleep(0.02)
        self.w.settle_wire()
        return self.w.lines()

    def test_bind_rules(self) -> None:
        r, port = self.rig, allocate_free_udp_port()
        nic = {"interfaces": [{"iface": "en9", "ip": "10.1.2.3"}]}
        self.refuses(ValueError, r.start_proxy, port, False, 0.5, bind_host="0.0.0.0")
        self.refuses(ValueError, r.start_proxy, port, False, 0.5, bind_host="0.0.0.0", allow_source_ip="10.1.2.9")
        with mock.patch.object(server, "discover_hardware", return_value=nic):
            self.refuses(ValueError, r.start_proxy, port, False, 0.5, bind_host="10.1.2.3", has="allow_source_ip")
            self.refuses(ValueError, r.start_proxy, port, False, 0.5, bind_host="10.1.2.4", allow_source_ip="10.1.2.9", has="not an address")
        self.refuses(ValueError, r.start_proxy, r.udp_port, False, 0.5)
        self.start()
        s = r.get_snapshot()["proxy"]
        self.assertEqual((s["running"], s["bind_host"], s["allow_source_ip"]), (True, "127.0.0.1", None))
        self.refuses(ValueError, r.configure_transport, "udp", udp_ip="127.0.0.1", udp_port=self.port, udp_bind_ip="127.0.0.1")

    def test_failed_bind_closes_the_socket_and_frees_the_port(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
            busy.bind(("127.0.0.1", 0))
            made, real = [], socket.socket
            with mock.patch.object(server.socket, "socket", side_effect=lambda *a: made.append(real(*a)) or made[-1]):
                self.refuses(RuntimeError, self.rig.start_proxy, busy.getsockname()[1], False, 0.5)
        self.assertEqual([s.fileno() for s in made], [-1])
        self.assertEqual((self.rig._reserved_proxy_port, self.rig.proxy_running), (None, False))

    def test_unlisted_sender_is_counted_and_dropped(self) -> None:
        self.start(allow_source_ip="127.0.0.9")
        self.feed(self.FRAME, b"P 2\r")
        s = self.rig.get_snapshot()["proxy"]
        self.assertEqual((s["packets"], s["dropped_packets"], s["last_frame"]), (0, 2, ""))
        self.assertIsNone(self.rig.proxy_preview_axes_u16)

    def test_view_only_moves_the_picture_and_nothing_else(self) -> None:
        r = self.rig
        self.start()
        self.feed(self.FRAME)
        s = r.get_snapshot()
        self.assertEqual((s["axes_u16"], s["ik"]["u16"], r.target_axes_u16), ([40000] * 6, [40000] * 6, [32767] * 6))

    def test_forwarding_owns_motion_but_can_always_be_stopped(self) -> None:
        r = self.rig
        self.w.udp()
        self.refuses(PermissionError, r.start_proxy, allocate_free_udp_port(), True, 1.0)
        self.w.ready()
        self.w.lift()
        r.set_safety(detached_bench_mode=True)
        self.start(forward=True)
        self.refuses(PermissionError, r.set_pose, {"roll": 1.0}, None, None)
        self.refuses(PermissionError, r.set_pose, {}, True, None)
        self.refuses(PermissionError, r.set_wave, "roll_rock", None, None)
        self.refuses(PermissionError, r.set_axes, [1] * 6)
        r.set_pose({}, False, None)
        r.set_wave("off", None, None)

    def test_mixed_batches(self) -> None:
        r = self.rig
        self.w.udp()
        self.w.ready()
        self.w.lift()
        self.start(forward=True)
        lines = self.feed(b"G 0 40 90 50 50 0 100\rP 0\rP 3\r" + self.FRAME)
        self.assertTrue(any(ln.startswith("A 1 ") for ln in lines), lines)
        self.assertEqual({ln for ln in lines if ln.startswith(("P", "G"))} - {"P0", LIFT_G}, set(), "Remote G, P 0 and P 3 are never relayed")
        lines = self.feed(self.FRAME + b"P 2\r")
        self.assertEqual((lines[-3:], r.power_state), (["P2"] * 3, "PARKING"))

    def test_remote_park_is_ignored_only_when_known_parked(self) -> None:
        r = self.rig
        self.w.udp()
        r.set_safety(armed=True)
        r.power_state = "PARKED"
        self.start(forward=True)
        self.assertEqual(self.feed(b"P 2\r"), [LIFT_G, "P2", "P2", "P2"])
        r.stop_proxy()
        r.set_safety(armed=False)
        self.w.ready()
        self.start(forward=True)
        self.assertEqual(self.feed(b"P 2\r", b"P 3\r"), [])


class TestFibreJobs(SimCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.py = Path(tmp.name) / "python"
        patch = mock.patch.object(server, "LEGACY_PY", self.py)
        patch.start()
        self.addCleanup(patch.stop)

    def fake_python(self, body: str) -> None:
        self.py.write_text("#!/bin/sh\n" + body)
        self.py.chmod(0o755)

    def calibrate(self) -> None:
        self.rig.set_safety(confirm_parked=True)
        self.rig.set_safety(detached_bench_mode=True)
        self.rig.run_axis_calibration("56", "axis0", False, True)

    def test_calibration_log_is_capped_and_result_is_strict_json(self) -> None:
        self.fake_python("i=0; while [ $i -lt 500 ]; do echo line$i; i=$((i+1)); done; echo 'RESULT:{\"ok\": true, \"R\": NaN}'")
        self.calibrate()
        self.w.wait_until(lambda: not self.rig.cal_status["running"], "the calibration to end")
        status = self.rig.cal_status
        self.assertEqual((len(status["log"]), status["log"][-1], status["result"]), (200, "line499", {"ok": True, "R": None}))

    def test_estop_aborts_calibration_and_reports_a_failed_idle(self) -> None:
        self.fake_python('case "$2" in *timeout=5\\)*) exit 1;; esac; exec sleep 30')
        self.calibrate()
        proc = self.rig._cal_proc
        self.refuses(server.CriticalStopFailure, self.rig.power_command, "estop")
        self.assertIsNotNone(proc.poll())
        self.assertEqual((self.rig.cal_status["running"], self.rig.cal_status["result"]["aborted"]), (False, True))

    def test_spin_monitor_reports_only_its_own_process(self) -> None:
        r = self.rig
        self.fake_python("exit 0")
        self.py.chmod(0o644)
        self.refuses(PermissionError, r.start_spin_monitor)
        self.assertFalse(r.spin_running, "A monitor that never started is not running")
        self.fake_python('echo "{\\"status\\": \\"live\\", \\"v\\": NaN}"; exec sleep 30')
        self.w.cdc()
        r.start_spin_monitor()
        self.assertEqual(r.transport, "sim", "Fibre needs the USB port")
        self.w.wait_until(lambda: r.spin_data.get("status") == "live", "spin data")
        self.assertIsNone(r.spin_data["v"])
        first = r._spin_proc
        r.start_spin_monitor()
        first.wait(3.0)
        time.sleep(0.1)
        self.assertTrue(r.spin_running, "The first reader ended and marked the second monitor as stopped")
        r.stop_spin_monitor()
        self.assertFalse(r.spin_running)

    def test_spin_monitor_shows_why_it_died(self) -> None:
        self.fake_python("echo 'TimeoutError: no ODrive'; exit 1")
        self.rig.start_spin_monitor()
        self.w.wait_until(lambda: not self.rig.spin_running, "the monitor to end")
        self.assertEqual(self.rig.spin_data, {"status": "error", "error": "TimeoutError: no ODrive"})


class TestHttpContracts(SimCase):
    def setUp(self) -> None:
        super().setUp()
        self.http = HttpFront(self.rig)
        self.addCleanup(self.http.close)

    def post(self, path: str, body: Any = None, **kwargs: Any) -> tuple[int, Any]:
        return self.http.post(path, body, **kwargs)

    def test_booleans_are_never_coerced(self) -> None:
        cases = (
            ("/api/safety", {"armed": "false"}), ("/api/safety", {"confirm_parked": 1}), ("/api/safety", {"confirm_parked": "true"}),
            ("/api/safety", {"detached_bench_mode": "x"}), ("/api/proxy", {"enabled": 1}), ("/api/proxy", {"enabled": True, "forward": "false"}),
            ("/api/calibration/spin", {"enabled": "false"}), ("/api/calibration/run", {"confirmed_safe": "false"}),
            ("/api/calibration/run", {"confirmed_safe": True, "enable_startup": "false"}), ("/api/pose", {"streaming": 1}),
        )
        for path, body in cases:
            with self.subTest(path=path, body=body):
                status, data = self.post(path, body)
                self.assertEqual((status, "boolean" in data["error"]), (400, True), data)

    def test_critical_flag_marks_failed_stops_only(self) -> None:
        r = self.rig
        self.w.udp()
        self.w.ready()
        for path, body in (("/api/power", {"action": "lift"}), ("/api/tuning", {"accel": 22}), ("/api/power", {"action": "resume"}),
                           ("/api/power", {"action": "nope"})):
            with self.failing_tx():
                status, data = self.post(path, body)
            self.assertNotEqual(status, 200)
            self.assertNotIn("critical_stop_failure", data)
        for path, body, want in (("/api/safety", {"armed": False}, 400), ("/api/power", {"action": "park"}, 500),
                                 ("/api/power", {"action": "estop"}, 500), ("/api/transport", {"mode": "sim"}, 400)):
            with self.subTest(path=path, body=body):
                r.set_safety(armed=False)
                r.console("c8")
                r.power_command("park")
                self.w.run(12)
                r.set_safety(armed=True)
                r.power_command("lift")
                with self.failing_tx("P"):
                    status, data = self.post(path, body)
                self.assertEqual((status, data.get("critical_stop_failure")), (want, True), data)

    def test_state_is_strict_json_with_every_height_unknown(self) -> None:
        r = self.rig
        self.w.udp()
        r.link.query_axis = "0"
        for line in ("D1 T1000 0 1 nan inf -inf nan inf nan", config_reply(120).replace("1.25", "nan")):
            r._handle_reply(r.link, line, "127.0.0.1")
        r.down_at = dict(UNKNOWN)
        state = self.http.state()
        self.assertIsNone(state["rig_down_remaining_s"])
        self.assertEqual((state["rig_down"], state["live_rig_down"], state["park_remaining_s"]), (False, False, 0.0))
        self.assertEqual({state["last_parsed"]["status"][k] for k in ("vbus_v", "iq_a", "pos_est")}, {None})
        self.assertIsNone(state["last_parsed"]["boards"]["120"]["0"]["config_dump"]["current_lim_tolerance"])
        self.assertEqual(set(state["ik"]), {"lengths_mm", "u16", "base_world", "plat_world", "clamped", "rpy", "feasible", "residual_mm"})
        client = SSEClient("127.0.0.1", self.http.port)
        self.addCleanup(client.close)
        self.assertIsNone(client.events[0]["rig_down_remaining_s"])

    def test_content_length_must_make_sense(self) -> None:
        for length, want in (("-5", 400), ("abc", 400), ("70000", 413)):
            with socket.create_connection(("127.0.0.1", self.http.port), timeout=3) as s:
                s.sendall(f"POST /api/heartbeat HTTP/1.0\r\nHost: 127.0.0.1:{self.http.port}\r\nContent-Type: application/json\r\n"
                          f"X-Dragonfly-Token: {server.SESSION_TOKEN}\r\nContent-Length: {length}\r\n\r\n".encode())
                self.assertIn(str(want).encode(), s.recv(200).split(b"\r\n")[0])
        self.assertEqual(self.post("/api/transport", {"mode": "udp", "udp_target_ip": 5})[0], 400)
        self.assertEqual(self.post("/api/nope")[0], 404)

    def test_foreign_pages_stay_out_even_in_unsafe_mode(self) -> None:
        for unsafe in (False, True):
            with mock.patch.object(server, "ALLOW_REMOTE_UNSAFE", unsafe):
                for origin in ("http://evil.example", "null"):
                    self.assertEqual(self.post("/api/power", {"action": "park"}, headers={"Origin": origin})[0], 403)
                self.assertEqual(self.post("/api/heartbeat", headers={"Host": "evil.example"})[0], 200 if unsafe else 403)

    def test_seventeenth_event_stream_is_refused(self) -> None:
        self.rig.subscribers.clear()
        clients = [SSEClient("127.0.0.1", self.http.port) for _ in range(16)]
        try:
            self.assertEqual(self.http.get("/api/events")[0], 429)
            clients.pop().close()
            self.w.wait_until(lambda: len(self.rig.subscribers) < 16, "the closed stream to be noticed")
            clients.append(SSEClient("127.0.0.1", self.http.port))
        finally:
            for client in clients:
                client.close()

    def test_stalled_event_reader_is_dropped(self) -> None:
        base = len(self.rig.subscribers)
        with mock.patch.object(server, "SSE_WRITE_TIMEOUT_S", 0.2), socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
            s.connect(("127.0.0.1", self.http.port))
            s.sendall(f"GET /api/events HTTP/1.0\r\nHost: 127.0.0.1:{self.http.port}\r\n\r\n".encode())
            self.w.wait_until(lambda: len(self.rig.subscribers) > base, "the stream to open")

            def dropped() -> bool:
                self.rig.broadcast_state()
                return len(self.rig.subscribers) == base
            self.w.wait_until(dropped, "the stalled reader to be dropped", timeout=15.0)

    def test_frontend_payloads_are_accepted_as_sent(self) -> None:
        r = self.rig
        self.assertEqual(self.post("/api/tuning", {"rpm_gain": 35})[0], 200)
        self.assertEqual(self.post("/api/tuning", {"vel_limit": 100, "accel": 100, "gain": 100, "response": 100, "travel": 100})[0], 200)
        self.assertEqual(r.tuning, {"vel_limit": 100, "accel": 100, "gain": 100, "response": 100, "rpm_gain": 35, "travel": 100})
        proxy = {"enabled": True, "listen_port": allocate_free_udp_port(), "bind_host": "127.0.0.1", "allow_source_ip": None,
                 "forward": True, "scale": 0.5}
        self.assertEqual(self.post("/api/proxy", {**proxy, "bind_host": "0.0.0.0"})[0], 400)
        status, res = self.post("/api/proxy", proxy)
        self.assertEqual((status, res["bind_host"], res["allow_source_ip"], res["forward"]), (200, "127.0.0.1", None, True))
        self.assertEqual(self.post("/api/pose", {"heave": 5.0})[0], 403)
        self.assertEqual(self.post("/api/pose", {"streaming": False})[0], 200)
        self.assertEqual(self.post("/api/wave", {"mode": "off"})[0], 200)
        self.assertEqual(self.http.get("/api/proxy")[1]["running"], True)
        self.assertEqual(self.post("/api/proxy", {"enabled": False})[1]["running"], False)

    def test_travel_is_ram_only_while_disarmed_and_parked(self) -> None:
        self.w.udp()
        self.http.confirm_parked()
        self.assertEqual(self.rig.power_state, "PARKED")
        self.assertEqual(self.post("/api/tuning", {"travel": 60})[0], 200)
        self.assertEqual((self.http.state()["tuning"]["travel"], self.w.lines()), (60, []))

    def test_disarm_always_leaves_bench_mode(self) -> None:
        self.w.udp()
        self.w.ready()
        self.assertEqual(self.post("/api/safety", {"detached_bench_mode": True})[1]["detached_bench_mode"], True)
        res = self.post("/api/safety", {"armed": False, "detached_bench_mode": True})[1]
        self.assertEqual((res["armed"], res["detached_bench_mode"]), (False, False))

    def test_event_stream_is_strict_json(self) -> None:
        for bad in (math.nan, math.inf):
            self.refuses(ValueError, server._sse_event, {"value": bad})

    def test_no_browser_means_no_snapshot_work(self) -> None:
        self.rig.subscribers.clear()
        with mock.patch.object(self.rig, "get_snapshot", side_effect=AssertionError("snapshot built for nobody")):
            self.rig.broadcast_state()


class TestShownPosition(SimCase):
    def test_picture_follows_the_output_and_the_travel_scale(self) -> None:
        r = self.rig
        r.power_command("lift")
        r.set_pose({"roll": 6.0}, None, None)
        self.w.run(4, 0.05)
        ik = r.get_snapshot()["ik"]
        self.assertAlmostEqual(ik["rpy"][0], 6.0, delta=0.05)
        self.assertTrue(ik["feasible"])
        self.assertEqual(ik["lengths_mm"], [round(v, 2) for v in server.axes_to_lengths(ik["u16"], 100)])
        r.apply_tuning({"travel": 50})
        half = r.get_snapshot()["ik"]
        self.assertEqual(half["lengths_mm"], [round(v, 2) for v in server.axes_to_lengths(half["u16"], 50)])
        self.assertLess(max(half["lengths_mm"]), min(ik["lengths_mm"]))

    def test_axis_override_is_what_the_picture_shows(self) -> None:
        r = self.rig
        r.set_axes([65535, 0, 0, 0, 0, 0])
        ik = r.get_snapshot()["ik"]
        self.assertEqual((ik["u16"], ik["feasible"]), ([65535, 0, 0, 0, 0, 0], False))
        self.assertTrue(all(math.isfinite(v) for row in ik["plat_world"] for v in row))

    def test_a_frozen_rig_is_shown_where_it_stopped(self) -> None:
        r = self.rig
        self.w.cdc()
        self.w.ready()
        self.w.lift()
        r.power_command("estop")
        self.w.run(5)
        self.assertTrue(all(abs(v - 32767) <= 1 for v in r.get_snapshot()["axes_u16"]))


class TestDiscovery(unittest.TestCase):
    IFCONFIG = ("lo0: flags\n\tinet 127.0.0.1 netmask 0xff000000\n"
                "en6: flags\n\tether a\n\tinet 169.254.7.1 netmask 0xffff0000 broadcast 169.254.255.255\n")

    def test_interfaces_are_parsed_and_a_hung_ifconfig_is_survived(self) -> None:
        with mock.patch.object(server.subprocess, "check_output", return_value=self.IFCONFIG) as ifconfig:
            self.assertEqual(server.discover_hardware()["interfaces"],
                             [{"iface": "en6", "ip": "169.254.7.1", "network": "169.254.0.0/16"}])
        self.assertLessEqual(ifconfig.call_args.kwargs["timeout"], 5)
        for exc in (OSError("x"), server.subprocess.TimeoutExpired("ifconfig", 3)):
            with mock.patch.object(server.subprocess, "check_output", side_effect=exc):
                self.assertEqual(server.discover_hardware()["interfaces"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
