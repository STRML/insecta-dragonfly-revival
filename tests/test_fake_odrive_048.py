#!/usr/bin/env python3
"""Unit tests for the 3-board Insecta ODrive 0.4.8-dev firmware simulator."""

from __future__ import annotations

import math
import select
import socket
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import hw_guard  # noqa: E402
from tests.fake_odrive_048 import (  # noqa: E402
    AXIS_ERROR_OVER_VOLTAGE,
    AXIS_ERROR_UNDER_VOLTAGE,
    BOARD_SPECS,
    FakeClock,
    FakeODrive048Board,
    FakeODriveCluster,
    strip_comment_and_verify_checksum,
    tokenize_wire_stream,
)

hw_guard.install()


def _with_xor(payload: str) -> bytes:
    xor = 0
    for b in payload.encode("ascii"):
        xor ^= b
    return f"{payload}*{xor}\r".encode("ascii")


class TestWireTokenizer(unittest.TestCase):
    def test_splits_cr_lf_bang_and_strips_comments_and_checksums(self) -> None:
        buf = bytearray(b"G 0 100 40 50 50 0 100;comment\rP3!P2\n")
        lines = tokenize_wire_stream(buf)
        self.assertEqual(lines, [b"G 0 100 40 50 50 0 100;comment", b"P3", b"P2"])
        self.assertEqual(bytes(buf), b"")
        self.assertEqual(strip_comment_and_verify_checksum(lines[0]), "G 0 100 40 50 50 0 100")

        good = _with_xor("c8")[:-1]
        self.assertEqual(strip_comment_and_verify_checksum(good), "c8")
        self.assertIsNone(strip_comment_and_verify_checksum(b"c8*999"))
        self.assertIsNone(strip_comment_and_verify_checksum(b"c8*abc"))


class TestFirmwareBugs(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.board = FakeODrive048Board(120, 35533162360918, self.clock)
        self.addCleanup(self.board.close)

    def test_bug1_g_vdiv_inversion_and_travel_clamp(self) -> None:
        self.board.feed(b"G 0 100 40 50 50 0 10\r")
        ax0 = self.board.axes[0]
        self.assertAlmostEqual(ax0.vel_limit, 204800.0, delta=0.1)
        self.assertAlmostEqual(ax0.travel, 0.20, places=5)
        self.assertEqual(self.board.violations(), [])

        self.board.feed(b"G 0 40 40 50 50 0 100\r")
        self.assertAlmostEqual(ax0.vel_limit, 512000.0, delta=1.0)
        self.assertAlmostEqual(ax0.travel, 1.0, places=5)

        self.board.feed(b"G 0 0 40 50 50 0 100\r")
        self.assertTrue(math.isinf(ax0.vel_limit))
        self.assertIn("inf_vel_violation", [v.kind for v in self.board.violations()])

    def test_bug2_p3_timing_sign_bug_runaway_and_a_hijack(self) -> None:
        self.board.feed(b"G 0 100 40 50 50 0 40\rP3\r")
        self.clock.advance(8.05)
        ax0 = self.board.axes[0]
        self.assertAlmostEqual(ax0.pos, 28000.0, delta=150.0)
        self.assertEqual(ax0.lift_state, 2.0)
        self.assertTrue(ax0.rpm_enable)
        self.assertFalse(self.board.axes[1].rpm_enable)

        self.board.feed(b"G 0 100 40 50 50 0 100\rP3\r")
        self.clock.advance(9.0)
        self.assertAlmostEqual(ax0.pos, 70000.0, delta=150.0)
        self.board.feed(b"G 0 100 40 50 50 0 40\rP3\r")
        self.clock.advance(20.0)
        self.assertEqual(ax0.pos, 140200.0)
        self.assertIn("runaway_up_violation", [v.kind for v in self.board.violations()])

        ax0.pos = 0.0
        self.board.clear_violations()
        self.board.feed(b"G 0 100 40 50 50 0 100\rP3\r")
        self.clock.advance(2.0)
        self.assertEqual(ax0.lift_state, 1.0)
        self.board.feed(b"A 1 32767\r")
        self.assertTrue(ax0.lift_hijacked)
        self.assertEqual(ax0.control_mode, 2)

    def test_bug3_dead_ov_fault_and_active_brake_clamp(self) -> None:
        self.board.set_vbus(27.0, vbus_initial=21.447)
        self.clock.advance(0.1)
        ax0 = self.board.axes[0]
        self.assertEqual(ax0.overvolt_cnt, 0)
        self.assertEqual(ax0.error & AXIS_ERROR_OVER_VOLTAGE, 0)
        self.assertGreater(ax0.undervolt_cnt, 0)
        self.assertTrue(ax0.brake_clamp_active)
        self.assertAlmostEqual(ax0.brake_duty, 0.80, places=3)

        self.board.set_vbus(7.0, vbus_initial=21.447)
        self.clock.advance(0.012)
        self.assertTrue(ax0.error & AXIS_ERROR_UNDER_VOLTAGE)

        ax0.dc_bus_overvoltage_trip_level = 25.0
        self.board.set_vbus(26.0, vbus_initial=24.0)
        self.assertFalse(ax0.brake_clamp_active)
        self.assertIn("dead_brake_violation", [v.kind for v in self.board.violations()])

    def test_bug4_p1_crushes_vel_limit_to_1991_floor_and_crawls_until_g(self) -> None:
        self.board.feed(b"G 0 100 40 50 50 0 100\rP3\r")
        self.clock.advance(9.5)
        self.board.feed(b"P1\r")
        self.clock.advance(0.5)
        ax0 = self.board.axes[0]
        self.assertAlmostEqual(ax0.vel_limit, 1991.39, delta=0.1)
        self.assertFalse(ax0.pausing)
        self.assertTrue(ax0.hold_zero)
        self.assertAlmostEqual(ax0.pause_ticks, 0.25, places=5)

        self.board.feed(b"P2\r")
        self.clock.advance(0.03)
        self.assertTrue(ax0.hold_zero)

        self.board.feed(b"P2\r")
        self.clock.advance(10.0)
        self.assertFalse(ax0.hold_zero)
        self.assertGreater(ax0.pos, 45000.0)

        self.board.feed(b"G 0 100 40 50 50 0 100\rP2\r")
        self.clock.advance(5.0)
        self.assertLessEqual(ax0.pos, 250.0)

    def test_bug5_charge_pump_latch_same_packet_p2_and_unlatch(self) -> None:
        self.board.feed(b"G 0 100 40 50 50 0 100\rP3\r")
        self.clock.advance(9.5)
        self.board.feed(b"A 1 40000\r")
        self.clock.advance(0.05)
        self.assertGreater(self.board.axes[0].pos, 70000.0)

        self.clock.advance(0.20)
        self.assertTrue(self.board.axes[0].hold_zero)
        pos_latched = self.board.axes[0].pos

        self.board.feed(b"A 1 20000\r")
        self.clock.advance(0.10)
        self.assertAlmostEqual(self.board.axes[0].pos, pos_latched, delta=1e-6)

        self.clock.advance(0.20)
        self.board.feed(b"P0\r")
        self.clock.advance(0.001)
        self.assertTrue(self.board.axes[0].hold_zero)

        self.board.feed(b"P2\rP2\rP2\r")
        self.clock.advance(0.05)
        self.assertTrue(self.board.axes[0].hold_zero)
        self.assertAlmostEqual(self.board.axes[0].pos, pos_latched, delta=1e-6)

        self.board.feed(b"P2\r")
        self.clock.advance(12.0)
        self.assertLessEqual(self.board.axes[0].pos, 250.0)

        self.board.feed(b"G 0 100 40 50 50 0 100\rP3\r")
        self.clock.advance(9.5)
        self.board.feed(b"A 1 32767\r")
        self.clock.advance(0.20)
        self.assertTrue(self.board.axes[0].hold_zero)
        self.board.feed(b"A 1 50000\r")
        self.clock.advance(0.025)
        self.assertTrue(self.board.axes[0].hold_zero)
        self.board.feed(b"P0\r")
        self.clock.advance(0.001)
        self.assertFalse(self.board.axes[0].hold_zero)
        self.board.feed(b"A 1 50000\r")
        self.clock.advance(0.05)
        self.assertGreater(self.board.axes[0].pos, 71000.0)

    def test_bug5_boot_24s_dead_timer_homing(self) -> None:
        self.board.reboot(uptime_ms=0.0)
        self.board.axes[0].pos = 6000.0
        self.clock.advance(23.9)
        self.assertTrue(self.board.axes[0].deadstop_calibrate)
        self.assertAlmostEqual(self.board.axes[0].pos, 6000.0, delta=1e-6)
        self.board.feed(b"A 1 50000\r")
        self.clock.advance(1.1)
        self.assertAlmostEqual(self.board.axes[0].pos, 4000.0, delta=50.0)
        self.assertAlmostEqual(self.board.axes[0].vel, -2000.0, delta=1.0)
        self.clock.advance(3.0)
        self.assertEqual(self.board.axes[0].pos, 0.0)
        self.assertTrue(self.board.axes[0].deadstop_found)
        self.assertFalse(self.board.axes[0].deadstop_calibrate)
        self.assertEqual(self.board.axes[0].control_mode, 3)
        self.assertEqual(self.board.axes[0].vel_setpoint, 0.0)

    def test_legacy_a_dropped_nan_propagates_x_broken_t_e_and_oob_c(self) -> None:
        self.assertEqual(self.board.feed(b"A 32767 32767 32767 32767 32767 32767 0 0 100 40 50 50 0 100\r"), [])

        self.board.feed(b"A 1 nan\r")
        self.assertTrue(math.isnan(self.board.axes[0].vel_setpoint))
        self.assertIn("nan_setpoint_violation", [v.kind for v in self.board.violations()])

        replies = self.board.feed(b"x 0 32767 1000\r")
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0].startswith(b"D1 T1010 0 1 "))
        self.assertAlmostEqual(self.board.axes[0].vel_limit, (1000.0 / 60.0) * 4096.0, delta=0.5)
        self.assertEqual(self.board.axes[0].vel_setpoint, 0.0)

        self.board.feed(b"T 48 6000\rE2 0.5\rT 100 9.0 -9.0 1.5 0.0\r")
        self.assertEqual(self.board.axes[0].sim_rpm, 6000.0)
        self.assertAlmostEqual(self.board.axes[0].throttle, 15.0, places=5)
        self.assertEqual(self.board.axes[0].bumps, [4.0, -4.0, 1.5, 0.0])

        self.assertEqual(self.board.feed(b"c8\r"), [b"D1 T999 0 35533162360918\r\n"])
        self.assertTrue(self.board.feed(b"C 7 0\r")[0].startswith(b"D1 T1000 0 0 "))
        self.assertTrue(self.board.feed(b"C 8 0\r")[0].startswith(b"D1 T1001 0 4 4096 1 "))
        self.assertEqual(self.board.feed(b"C 8 2\r"), [])
        self.assertIn("oob_axis_violation", [v.kind for v in self.board.violations()])

        locked = FakeODrive048Board(120, 35533162360918, self.clock, serial_lock_target=35700666019926)
        try:
            self.assertEqual(locked.feed(b"C 8 0\r"), [])
            self.assertEqual(locked.feed(b"c8\r"), [b"D1 T999 0 35533162360918\r\n"])
        finally:
            locked.close()


class TestFakeODriveCluster(unittest.TestCase):
    def test_udp_fanout_c8_and_dead_modes(self) -> None:
        clock = FakeClock()
        with FakeODriveCluster(clock=clock) as cluster:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.addCleanup(sock.close)
            sock.settimeout(0.5)
            sock.sendto(b"c8\r", ("127.0.0.1", cluster.udp_port))
            replies = sorted(sock.recv(256).decode().strip() for _ in range(3))
            expected = sorted(f"D1 T999 0 {sn}" for _, sn in BOARD_SPECS)
            self.assertEqual(replies, expected)

            cluster.udp_drop_replies = True
            sock.sendto(b"c8\r", ("127.0.0.1", cluster.udp_port))
            sock.settimeout(0.1)
            with self.assertRaises(socket.timeout):
                sock.recv(256)

            cluster.udp_drop_replies = False
            cluster.udp_dead = True
            before = len(cluster.udp_rx_log)
            sock.sendto(b"G 0 100 40 50 50 0 100\rP3\r", ("127.0.0.1", cluster.udp_port))
            with self.assertRaises(socket.timeout):
                sock.recv(256)
            self.assertGreaterEqual(len(cluster.udp_rx_log), before + 1)
            self.assertTrue(cluster.all_down())

            cluster.udp_dead = False
            before = len(cluster.udp_rx_log)
            sock.sendto(b"G 0 100 40 50 50 0 100\rP3\r", ("127.0.0.1", cluster.udp_port))
            deadline = time.monotonic() + 1.0
            while len(cluster.udp_rx_log) <= before and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertGreater(len(cluster.udp_rx_log), before)
            # Wait briefly for the server thread to finish feeding all 3 boards.
            deadline = time.monotonic() + 1.0
            while any(b.axes[0].lift_state != 1.0 for b in cluster.boards.values()) and time.monotonic() < deadline:
                time.sleep(0.005)
            clock.advance(9.5)
            self.assertFalse(cluster.all_down())
            for pos in cluster.all_positions().values():
                self.assertAlmostEqual(pos, 70000.0, delta=150.0)

    def test_cdc_socketpair_and_pty_work_with_select(self) -> None:
        for use_socketpair in (True, False):
            with self.subTest(use_socketpair=use_socketpair):
                clock = FakeClock()
                with FakeODriveCluster(clock=clock, cdc_board_id=122, use_socketpair=use_socketpair) as cluster:
                    cluster.cdc.write(b"c8\r")
                    cluster.cdc.flush()
                    ready, _, _ = select.select([cluster.cdc], [], [], 1.0)
                    self.assertEqual(ready, [cluster.cdc])
                    data = cluster.cdc.read(256)
                    self.assertIn(b"D1 T999 0 35700666019926", data)

    def test_p1_chunk_invariance_boot_speed_and_gui_parser_compat(self) -> None:
        from gui.server import parse_insecta_reply
        from tests.fake_odrive_048 import P1_DECAY_FACTOR, _f32

        ref = _f32(204800.0)
        ticks = 0
        while ref >= 2000.0:
            ref = _f32(ref * P1_DECAY_FACTOR)
            ticks += 1
        self.assertEqual(ticks, 461)

        for chunk_s in (0.000125, 0.001, 0.01, 0.057625, 0.5):
            with self.subTest(chunk_s=chunk_s):
                clk = FakeClock()
                brd = FakeODrive048Board(120, 35533162360918, clk)
                try:
                    brd.feed(b"G 0 100 40 50 50 0 100\rP1\r")
                    elapsed = 0.0
                    while elapsed < 0.1:
                        clk.advance(chunk_s)
                        elapsed += chunk_s
                    self.assertEqual(brd.axes[0].vel_limit, ref)
                    self.assertFalse(brd.axes[0].pausing)
                    self.assertTrue(brd.axes[0].hold_zero)
                finally:
                    brd.close()

        clk = FakeClock()
        brd = FakeODrive048Board(122, 35700666019926, clk, booted=False)
        try:
            for cmd in (b"c8\r", b"C 8 0\r", b"C 8 1\r", b"C 7 0\r", b"C 7 1\r", b"x 0 32767 1000\r"):
                reps = brd.feed(cmd)
                self.assertEqual(len(reps), 1, cmd)
                parsed = parse_insecta_reply(reps[0].decode())
                self.assertIsNotNone(parsed, reps[0])
                self.assertNotEqual(parsed["type"], "raw", reps[0])
            brd.axes[0].pos = 140000.0
            t0 = time.perf_counter()
            clk.advance(95.0)
            self.assertLess((time.perf_counter() - t0) * 1000.0, 50.0)
            self.assertEqual(brd.axes[0].pos, 0.0)
            self.assertTrue(brd.axes[0].deadstop_found)
        finally:
            brd.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
