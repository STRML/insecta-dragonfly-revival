#!/usr/bin/env python3
"""
Stateful Safety Fuzzer & Regression Test Suite for Dragonfly Mission Control
(gui/server.py).

Zero real hardware required:
  - MockUDPReceiver: real loopback UDP socket capturing every packet with monotonic timestamps.
  - MockCDCReceiver: real POSIX PTY (os.openpty) simulating a USB CDC board with raw termios.
  - LiveServerHarness: real QuietThreadingHTTPServer on 127.0.0.1 ephemeral port + SSE client.

Run with zero third-party dependencies:
    python3 -m unittest -v tests/test_gui_safety.py
"""

from __future__ import annotations

import http.client
import io
import json
import math
import os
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
from pathlib import Path
from typing import Any, Callable
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gui import server  # noqa: E402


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
                if cmd == "c8":
                    try:
                        self.sock.sendto(b"D1 T999 0 35700666019926\r\n", addr)
                    except OSError:
                        pass
                elif cmd.startswith("C 8 "):
                    try:
                        self.sock.sendto(
                            b"D1 T1001 0 4 4096 1 1 25 15 70 1.25 30 150 1 1 2 600\r\n",
                            addr,
                        )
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


class MockCDCReceiver:
    """Real POSIX PTY simulating a USB CDC Dragonfly board (captures every CR line)."""

    def __init__(self, auto_reply: bool = True) -> None:
        self.master_fd, self.slave_fd = os.openpty()
        self.slave_path: str = os.ttyname(self.slave_fd)
        self.auto_reply = auto_reply

        # Put slave into raw mode right away so nothing echoes before server opens it.
        attrs = termios.tcgetattr(self.slave_fd)
        attrs[0] = attrs[1] = attrs[3] = 0
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        termios.tcsetattr(self.slave_fd, termios.TCSANOW, attrs)
        os.set_blocking(self.master_fd, False)

        self._lock = threading.Lock()
        self._lines: list[tuple[float, bytes]] = []
        self._partial = bytearray()
        self._raw_chunks: list[tuple[float, bytes]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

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
                self._raw_chunks.append((ts, chunk))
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
                    cmd = frame.decode("ascii", "ignore").strip()
                    reply: bytes | None = None
                    if cmd == "c8":
                        reply = b"D1 T999 0 35700666019926\r\n"
                    elif cmd.startswith("C 8 "):
                        reply = b"D1 T1001 0 4 4096 1 1 25 15 70 1.25 30 150 1 1 2 600\r\n"
                    elif cmd.startswith("x "):
                        reply = b"D1 T1010 0 0 100.0 1000.0\r\n"
                    if reply is not None:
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
            self._raw_chunks.clear()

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
                                self.events.append(json.loads(line[6:]))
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


class LiveServerHarness:
    """Starts a fresh RigController + QuietThreadingHTTPServer + MockUDP + MockCDC."""

    def __init__(self, start_sse: bool = True, udp_auto_reply: bool = True, cdc_auto_reply: bool = True) -> None:
        self._saved_rig = server.RIG
        self._saved_hosts = set(server.ALLOWED_HOSTS)
        self._saved_origins = set(server.ALLOWED_ORIGINS)
        self._saved_remote = server.ALLOW_REMOTE_UNSAFE

        self.rig = server.RigController()
        self.all_wire_logs: list[tuple[str, str]] = []
        self._log_lock = threading.Lock()
        orig_log_wire = self.rig.log_wire

        def _spy_log_wire(direction: str, payload: str, parsed: dict[str, Any] | None = None) -> None:
            with self._log_lock:
                self.all_wire_logs.append((direction, payload))
            orig_log_wire(direction, payload, parsed)

        self.rig.log_wire = _spy_log_wire  # type: ignore[method-assign]
        server.RIG = self.rig

        self.httpd = server.QuietThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port: int = self.httpd.server_address[1]
        server.ALLOW_REMOTE_UNSAFE = False
        server.ALLOWED_HOSTS.clear()
        server.ALLOWED_HOSTS.update({
            f"127.0.0.1:{self.port}",
            f"localhost:{self.port}",
            f"[::1]:{self.port}",
        })
        server.ALLOWED_ORIGINS.clear()
        server.ALLOWED_ORIGINS.update({
            f"http://127.0.0.1:{self.port}",
            f"http://localhost:{self.port}",
            f"http://[::1]:{self.port}",
        })

        self._srv_thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._srv_thread.start()

        self.udp = MockUDPReceiver(auto_reply=udp_auto_reply)
        self.cdc = MockCDCReceiver(auto_reply=cdc_auto_reply)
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
            ctype = resp_hdrs.get("content-type", "")
            parsed: Any
            if "application/json" in ctype:
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except ValueError:
                    parsed = raw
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
        """Fast-forward a timed P 2 descent. A rig that is raised with no Park running stays raised."""
        with self.rig.lock:
            if math.isfinite(self.rig.rig_down_at):
                self.rig.rig_down_at = time.monotonic() - 0.01
        time.sleep(0.05)

    def worker_loop_exceptions(self) -> list[str]:
        with self._log_lock:
            return [msg for d, msg in self.all_wire_logs if "Worker loop exception" in msg]

    def close(self) -> None:
        self.close_all_sse()
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        if self._srv_thread.is_alive():
            self._srv_thread.join(timeout=2.0)
        try:
            self.rig.shutdown()
        except Exception:
            pass
        self.udp.close()
        self.cdc.close()

        server.RIG = self._saved_rig
        server.ALLOWED_HOSTS.clear()
        server.ALLOWED_HOSTS.update(self._saved_hosts)
        server.ALLOWED_ORIGINS.clear()
        server.ALLOWED_ORIGINS.update(self._saved_origins)
        server.ALLOW_REMOTE_UNSAFE = self._saved_remote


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
    try:
        server.RIG.shutdown()
    except Exception:
        pass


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
        p2s = [ln for _, ln in self.h.udp.lines() if ln == "P2"]
        self.assertEqual(len(p2s), 3)

        # Stale token on Lift MUST still be 403!
        st, _ = self.h.post("/api/power", {"action": "lift"}, include_token=False)
        self.assertEqual(st, 403)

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
        lifting_lines = [ln for _, ln in self.h.udp.lines()]
        self.assertEqual(len(lifting_lines), 2, f"Expected G 0 + P3 during LIFTING, got: {lifting_lines}")
        g0 = parse_g0_cmd(lifting_lines[0])
        self.assertIsNotNone(g0, f"Expected G 0 before P3 on UDP, got: {lifting_lines[0]!r}")
        assert g0 is not None
        self.assertEqual(g0["vel_limit"], 100)
        self.assertEqual(lifting_lines[1], "P3")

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

        flush_calls: list[int] = []
        real_tcflush = termios.tcflush

        def _spy_tcflush(fd: int, queue_selector: int) -> None:
            flush_calls.append(queue_selector)
            real_tcflush(fd, queue_selector)

        termios.tcflush = _spy_tcflush  # type: ignore[assignment]
        try:
            self.h.cdc.clear()
            self.assertEqual(self.h.post("/api/power", {"action": "estop"})[0], 200)
        finally:
            termios.tcflush = real_tcflush  # type: ignore[assignment]

        time.sleep(0.2)
        self.assertIn(termios.TCOFLUSH, flush_calls, "Expected termios.tcflush(fd, TCOFLUSH) on CDC E-STOP")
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
        orig_discover = server.discover_hardware
        orig_nametoindex = socket.if_nametoindex
        orig_socket_cls = socket.socket
        orig_platform = sys.platform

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

        try:
            server.discover_hardware = lambda: {"interfaces": [{"iface": "en6", "ip": "169.254.104.173"}]}  # type: ignore[assignment]
            socket.if_nametoindex = lambda name: 17 if name == "en6" else 1  # type: ignore[assignment]
            socket.socket = _SpySocket  # type: ignore[assignment]
            sys.platform = "darwin"
            self.h.rig.configure_transport(
                "udp",
                udp_ip="127.0.0.1",
                udp_port=self.h.udp.port,
                udp_bind_ip="169.254.104.173",
            )
            self.assertIn(
                (socket.IPPROTO_IP, 25, struct.pack("I", 17)),
                recorded_sockopts,
                f"Expected IP_BOUND_IF=25 with ifindex 17 for en6, got {recorded_sockopts}",
            )
        finally:
            server.discover_hardware = orig_discover  # type: ignore[assignment]
            socket.if_nametoindex = orig_nametoindex  # type: ignore[assignment]
            socket.socket = orig_socket_cls  # type: ignore[assignment]
            sys.platform = orig_platform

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

class TestStatefulSafetyFuzzer(unittest.TestCase):
    SEEDS = (101, 202, 303, 404, 505)
    STEPS_PER_SEED = 320  # 5 * 320 = 1,600 randomized steps

    def _run_seed(self, seed: int, steps: int) -> dict[str, int]:
        rng = random.Random(seed)
        h = LiveServerHarness(start_sse=True)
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
        # Rig height inferred from wire traffic alone: P3 raises it, and only two P2 plus a full descent lower it.
        wire_raised = False
        wire_p2_ts: list[float] = []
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

                elif act == "advance_lift_settle":
                    h.settle_lift_now()
                    if rng.random() < 0.7:
                        h.settle_descent_now()
                        descent_skipped = True

                elif act == "pause":
                    st, resp = h.post("/api/power", {"action": "pause"})
                    if pstate in ("LIFTING", "PARKING"):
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
                        g0 = parse_g0_cmd(cmd)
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

                # Invariant 7: P3 never leaves while the wire history says the rig is still up
                wire = sorted(new_udp + new_cdc)
                for ts, raw in wire:
                    cmd = raw.decode("ascii", "replace").strip().replace(" ", "")
                    if cmd == "P2":
                        wire_p2_ts.append(ts)
                    elif cmd == "P1":
                        wire_p2_ts.clear()
                    elif cmd == "P3":
                        descended = len(wire_p2_ts) >= 2 and (ts - wire_p2_ts[-1]) > 11.0
                        self.assertTrue(not wire_raised or descended,
                                        f"{step_desc}: INVARIANT 7 VIOLATION - P3 sent while the rig is raised, history={history}")
                        wire_raised = True
                        wire_p2_ts.clear()
                if descent_skipped:
                    if len(wire_p2_ts) >= 2:
                        wire_raised = False
                    descent_skipped = False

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
                # 500 is only acceptable if E-STOP/Park hit a mid-switch closed socket; never 500 on anything else
                if st >= 500 and not (path == "/api/power" and body.get("action") in ("estop", "park")):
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
        wire = [ln for rx in (self.h.udp, self.h.cdc) for _, ln in rx.lines()]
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
        self.h.cdc.clear()
        self.assertEqual(self.h.configure_udp()[0], 200)
        lines = [ln for _, ln in self.h.cdc.lines()]
        self.assertTrue(lines and lines[0].startswith("G 0 100 "), lines)
        self.assertEqual(lines[1:], ["P 2"] * 3)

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
                self.h.rig.rig_down_at = 0.0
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
                self.assertTrue(rx.wait_for(lambda p: any(re.match(rb"P ?3", b) for _, b in p)))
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
                    self.h.rig.rig_down_at = 0.0
                    self.lift()
                    self.h.udp.clear()
                    self.h.cdc.clear()
                    with self.hook_send("P2", switch):
                        self.assertEqual(stop()[0], 200)
                    self.assertTrue(self.h.udp.wait_for(lambda p: sum(b.strip() == b"P2" for _, b in p) == frames))
                    self.assertEqual(self.h.cdc.lines(), [])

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
        self.arm()
        self.assertEqual(self.power("lift")[0], 200)

    def test_estop_racing_a_velocity_restore_keeps_it_marked_crushed(self) -> None:
        for action in ("park", "lift"):
            with self.subTest(action=action):
                self.h.rig.rig_down_at = 0.0
                self.assertEqual(self.h.configure_cdc()[0], 200)
                self.arm()
                self.h.rig._mark_crushed()
                with self.hook_send("G ", self.estop):
                    self.assertEqual(self.power(action)[0], 500)
                self.assertTrue(self.h.rig._crushed_over)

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
        self.assertNotIn("P3", [ln.strip() for _, ln in self.h.udp.lines()])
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
