"""CLI tool, config and FlyPT profile tests: real command lines against loopback UDP and fake odrive / pyserial. No hardware."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
for entry in (TOOLS, ROOT / "tests"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import hw_guard  # noqa: E402

hw_guard.install()

import build_odrive_056_24v as builder  # noqa: E402
import patch_insecta_fw as patcher  # noqa: E402
import probe_eth_bridge  # noqa: E402
import probe_odrive  # noqa: E402
import track_a_configure as track_a  # noqa: E402
import udp_rig_test  # noqa: E402

CONFIGS = ROOT / "build/configs"
TRACK_A = CONFIGS / "track-a-insecta-0.4.8"
TRACK_B = CONFIGS / "track-b-odrive-0.5.6-24v"
FULL_DUMP = ROOT / "odrive/firmware-axis-56.bin"
UNLOCKED_BIN = ROOT / "build/insecta-0.4.8/insecta-0.4.8-unlocked-no-nvm.bin"
SERIALS = {"12": "0x205135853056", "34": "0x207c35853056", "56": "0x207835843056"}

# time.sleep only advances this process's clock, so a 12 s index-search timeout or a reboot wait costs nothing
FAKE_ODRIVE = '''
import atexit, json, os, time
__insecta_fake__ = True
CFG = json.load(open(os.environ["FAKE_CFG"]))
STUCK = os.environ.get("FAKE_STUCK", "")
MODES = set(os.environ.get("FAKE_MODE", "").split(","))
NVM = {}
CALLS = open(os.environ["FAKE_CALLS"], "a")

slept = 0.0
real_monotonic = time.monotonic
def fake_sleep(seconds):
    global slept
    slept += seconds
time.sleep = fake_sleep
time.monotonic = lambda: real_monotonic() + slept
atexit.register(lambda: print("slept", slept, file=CALLS, flush=True))

class Node:
    def __init__(self, data, path=""):
        object.__setattr__(self, "_p", path)
        for k, v in data.items():
            object.__setattr__(self, k, Node(v, f"{path}.{k}") if isinstance(v, dict) else v)
    def __setattr__(self, k, v):
        path = f"{self._p}.{k}"
        print("set", path, v, file=CALLS)
        if path != STUCK:
            object.__setattr__(self, k, v)
        if k == "requested_state":
            finished = v == 6 and "index_hangs" not in MODES
            object.__setattr__(self, "current_state", 1 if finished else v)
            if finished and "index_fails" in MODES:
                object.__setattr__(self.encoder, "is_ready", False)
            if v == 8 and "loop_fails" in MODES:
                object.__setattr__(self, "error", 64)

def dump(node):
    return {k: dump(v) if isinstance(v, Node) else v for k, v in vars(node).items() if k != "_p"}

class Board(Node):
    def save_configuration(self):
        print("save", file=CALLS)
        if "save_fails" in MODES:
            raise OSError("flash write failed")
        NVM["data"] = dump(self)
    def reboot(self):
        print("reboot", file=CALLS)
        if "no_reboot" in MODES:
            NVM["data"] = dump(self)
            return
        if "no_nvm" in MODES:
            NVM["data"]["user_config_loaded"] = False
        if "reverts" in MODES:
            NVM["data"]["axis1"]["controller"]["config"]["vel_limit"] = 1.0
        if "homing" in MODES or "homing_early" in MODES:
            for ax in ("axis0", "axis1"):
                NVM["data"][ax]["controller"]["config"].update(deadstop_calibrate=True, control_mode=2)
        NVM["data"]["system_stats"]["uptime"] = 24000 if "homing" in MODES else 900

def find_any(serial_number=None, timeout=None):
    if "absent" in MODES or (serial_number is not None and "gone" in MODES):
        return None
    if serial_number is not None and "data" in NVM:
        return Board(NVM["data"])
    base = json.loads(json.dumps(CFG))
    base.update(serial_number=int(os.environ["FAKE_SERIAL"], 16), hw_version_major=3, hw_version_minor=6,
                hw_version_variant=24, fw_version_major=0, fw_version_minor=4, fw_version_revision=8,
                fw_version_unreleased=1, vbus_voltage=21.4, user_config_loaded=True, system_stats={"uptime": 60000})
    for ax in ("axis0", "axis1"):
        base[ax].update(current_state=1, requested_state=1, error=0)
        base[ax]["motor"].update(error=0, is_calibrated=f"{ax}_motor_uncalibrated" not in MODES)
        base[ax]["encoder"].update(error=0, is_ready=f"{ax}_encoder_not_ready" not in MODES, pos_estimate=0.0)
        base[ax]["config"].update(startup_closed_loop_control=True, startup_encoder_index_search=True)
        base[ax]["controller"]["config"]["vel_limit"] = 1.0
    return Board(base)
'''

# Answers every write, as the firmware does, so an undrained reply is left in the pipe
FAKE_SERIAL = '''
import array, fcntl, os, termios
class Serial:
    def __init__(self, port, baud, timeout=None):
        if port == "unplugged":
            raise OSError("could not open port")
        print("OPEN", port, baud, flush=True)
        self.rx, self.tx = os.pipe()
    def __enter__(self): return self
    def __exit__(self, *a):
        os.set_blocking(self.rx, False)
        try:
            left = os.read(self.rx, 65536)
        except BlockingIOError:
            left = b""
        print("UNREAD", len(left), flush=True)
    @property
    def in_waiting(self):
        waiting = array.array("i", [0])
        fcntl.ioctl(self.rx, termios.FIONREAD, waiting)
        return waiting[0]
    def fileno(self): return self.rx
    def write(self, b):
        print("WIRE", repr(b), flush=True)
        os.write(self.tx, b"D1 " + b)
    def flush(self): pass
    def read(self, n): return os.read(self.rx, n)
'''

FAKE_PROBE_ODRIVE = '''
import json, os
from types import SimpleNamespace
__insecta_fake__ = True
def find_any(timeout=None):
    print("TIMEOUT", timeout)
    return json.loads(os.environ["FAKE_BOARD"], object_hook=lambda d: SimpleNamespace(**d))
'''


def run_tool(name: str, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-B", str(TOOLS / name), *args], capture_output=True, text=True,
                          timeout=60, env=hw_guard.child_env({**os.environ, **(env or {})}))


def call_main(tool: Any, *args: str) -> subprocess.CompletedProcess[str]:
    """Same command line without a new process, for long tables of refusals."""
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(sys, "argv", [tool.__name__, *args]), mock.patch.dict(os.environ, INSECTA_NO_HARDWARE="1"), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = tool.main()
        except SystemExit as exc:
            code = exc.code
    return subprocess.CompletedProcess(args, code, out.getvalue(), err.getvalue())


def reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not RFC 8259 JSON")


def strict_json(text: str) -> Any:
    return json.loads(text, parse_constant=reject_constant)


def nested(data: dict[str, Any], path: str) -> Any:
    for key in path.split("."):
        data = data[key]
    return data


def with_value(data: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    out = json.loads(json.dumps(data))
    *parents, leaf = path.split(".")
    nested(out, ".".join(parents))[leaf] = value
    return out


class TempDirTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def files(self, folder: Path | None = None) -> list[str]:
        return sorted(p.name for p in (folder or self.tmp).iterdir())


class TestUdpRigTest(TempDirTest):
    def setUp(self) -> None:
        super().setUp()
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rx.bind(("127.0.0.1", 0))
        self.addCleanup(self.rx.close)
        self.net = ("--host", "127.0.0.1", "--port", str(self.rx.getsockname()[1]))

    def received(self) -> list[str]:
        self.rx.settimeout(0.02)
        out = []
        while True:
            try:
                out.append(self.rx.recv(4096).decode())
            except socket.timeout:
                return out

    def udp(self, *args: str) -> subprocess.CompletedProcess[str]:
        return run_tool("udp_rig_test.py", "udp", *args)

    def test_park_repeats_p2(self) -> None:
        self.assertEqual(self.udp("p2", *self.net).returncode, 0)
        self.assertEqual(self.received(), ["P2\r"] * 3)

    def test_lift_needs_confirmation_unless_dry(self) -> None:
        res = self.udp("p3", *self.net)
        self.assertEqual((res.returncode, self.received()), (2, []))
        self.assertIn("--confirm-parked", res.stderr)
        res = self.udp("p3", "--dry-run", *self.net)
        self.assertEqual((res.returncode, self.received()), (0, []))
        self.assertIn(r"b'G 0 100 40 50 50 0 100\rP3\r'", res.stdout)
        self.assertEqual(self.udp("p3", "--confirm-parked", *self.net).returncode, 0)
        self.assertEqual(self.received(), ["G 0 100 40 50 50 0 100\rP3\r"])

    def test_center_unlatches_with_a_frame_20_ms_then_p0(self) -> None:
        frame = "".join(f"A {i} 32767\r" for i in range(1, 7))
        steps: list[tuple[list[str], float]] = []
        real_sleep = time.sleep

        def spy(delay: float) -> None:
            steps.append((self.received(), delay))
            real_sleep(delay)

        argv = ["udp_rig_test.py", "udp", "center", "--at-center", "--duration", "0.1", "--interval-ms", "50", *self.net]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(udp_rig_test.time, "sleep", spy), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(udp_rig_test.main(), 0)
        self.assertEqual(steps[:2], [(["G 0 100 40 50 50 0 100\r" + frame], 0.02), (["P0\r", frame], 0.05)])

    def test_nudge_moves_only_the_named_axis(self) -> None:
        for axis, delta, target in (("5", "500", "33267"), ("6", "-10000", "22767"), ("1", "10000", "42767")):
            with self.subTest(axis=axis):
                res = self.udp("nudge", "--axis", axis, f"--delta={delta}", "--duration", "0.05", "--at-center", *self.net)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(set(re.findall(r"A (\d) (\d+)", "".join(self.received()))), {(axis, target)})

    def test_motion_requires_at_center_confirmation(self) -> None:
        for action in ("center", "nudge"):
            with self.subTest(action=action):
                res = self.udp(action, "--duration", "0.1", *self.net)
                self.assertEqual((res.returncode, self.received()), (2, []))
                self.assertIn("--at-center", res.stderr)

    def test_unsafe_values_send_nothing(self) -> None:
        bad = [("--vel", v) for v in ("99", "101", "0")] + [("--accel", "-1"), ("--gain", "-1"), ("--response", "-1")]
        bad += [("--travel", v) for v in ("19", "101")]
        bad += [("--interval-ms", v) for v in ("140", "4.99", "nan", "inf", "-5")]
        bad += [("--duration", v) for v in ("nan", "inf", "-1", "0", "601")]
        bad += [("--axis", v) for v in ("0", "7")] + [("--delta", v) for v in ("10001", "-10001")]
        for option, value in bad:
            with self.subTest(option=option, value=value):
                res = call_main(udp_rig_test, "udp", "nudge", "--at-center", *self.net, f"{option}={value}")
                self.assertEqual((res.returncode, self.received()), (2, []))
                self.assertIn(option, res.stderr, "refused for another reason")
        for port in ("0", "65536", "-1"):
            with self.subTest(port=port):
                res = call_main(udp_rig_test, "udp", "p2", "--host", "127.0.0.1", f"--port={port}")
                self.assertEqual(res.returncode, 2)
                self.assertIn("1..65535", res.stderr)

    def test_limits_themselves_are_accepted(self) -> None:
        for option, value in (("--interval-ms", "5"), ("--interval-ms", "139.9"), ("--travel", "20"), ("--accel", "0"), ("--port", "65535")):
            with self.subTest(option=option, value=value):
                self.assertEqual(call_main(udp_rig_test, "udp", "center", "--dry-run", f"{option}={value}").returncode, 0)

    def test_interrupt_parks_and_ignores_a_second_ctrl_c(self) -> None:
        proc = subprocess.Popen([sys.executable, "-B", str(TOOLS / "udp_rig_test.py"), "udp", "center", "--at-center",
                                 "--duration", "20", *self.net], stdout=subprocess.DEVNULL, env=hw_guard.child_env())
        self.addCleanup(proc.kill)
        self.rx.settimeout(10.0)
        self.rx.recv(4096)
        proc.send_signal(signal.SIGINT)
        while self.rx.recv(4096) != b"P2\r":
            pass
        proc.send_signal(signal.SIGINT)
        self.assertEqual(proc.wait(10.0), 0)
        self.assertEqual(self.received(), ["P2\r"] * 2)

    def test_no_hardware_refuses_the_real_network(self) -> None:
        for args in (("p2",), ("p3", "--confirm-parked"), ("center", "--at-center"), ("p2", "--host", "192.0.2.1"),
                     ("p2", "--host", "127.0.0.1", "--bind-ip", "192.0.2.1")):
            with self.subTest(args=args):
                res = self.udp(*args)
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertIn("while INSECTA_NO_HARDWARE=1", res.stderr)

    @unittest.skipUnless(sys.platform == "darwin", "IP_BOUND_IF exists only on macOS")
    def test_unknown_interface_is_a_clean_error(self) -> None:
        for args in (("p2",), ("p3", "--confirm-parked"), ("center", "--at-center")):
            with self.subTest(args=args):
                res = self.udp(*args, "--iface", "nope9", *self.net)
                self.assertEqual((res.returncode, self.received()), (1, []))
                self.assertRegex(res.stderr, r"\AError: .*\n\Z")


    @unittest.skipUnless(sys.platform == "darwin", "IP_BOUND_IF exists only on macOS")
    def test_iface_pins_the_socket_to_that_nic(self) -> None:
        ip_bound_if = 25
        pinned = udp_rig_test._make_udp_socket("127.0.0.1", "", "lo0")
        self.addCleanup(pinned.close)
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(probe.close)
        probe_eth_bridge._bind_iface_darwin(probe, "lo0")
        for sock in (pinned, probe):
            self.assertEqual(sock.getsockopt(socket.IPPROTO_IP, ip_bound_if), socket.if_nametoindex("lo0"))


class TestSerialRigTest(TempDirTest):
    def setUp(self) -> None:
        super().setUp()
        (self.tmp / "serial.py").write_text(FAKE_SERIAL)
        self.env = {"PYTHONPATH": str(self.tmp)}

    def serial(self, mode: str, *args: str, port: str = "fake") -> tuple[subprocess.CompletedProcess[str], list[str]]:
        res = run_tool("udp_rig_test.py", mode, "--port", port, *args, env=self.env)
        return res, self.wire(res.stdout)

    @staticmethod
    def wire(stdout: str) -> list[str]:
        return re.findall(r"WIRE b'(.*?)\\[rn]'", stdout)

    def test_each_action_sends_its_native_command(self) -> None:
        tuning = "G 0 100 40 50 50 0 100"
        cases = [(("c8",), ["c8"]), (("c80",), ["C 8 0"]), (("c81",), ["C 8 1"]), (("c70",), ["C 7 0"]), (("c71",), ["C 7 1"]),
                 (("p2",), ["P 2"] * 3), (("p3", "--confirm-parked"), [tuning, "P 3"]),
                 (("p3", "--confirm-parked", "--travel", "20", "--vel", "100"), ["G 0 100 40 50 50 0 20", "P 3"])]
        for args, expected in cases:
            with self.subTest(args=args):
                res, wire = self.serial("serial-a", *args)
                self.assertEqual((res.returncode, wire), (0, expected), res.stderr)
                self.assertIn("OPEN fake 460800", res.stdout)
                self.assertIn("UNREAD 0", res.stdout)
        res, _ = self.serial("serial-a", "c8")
        self.assertIn(r"RX: b'D1 c8\r'", res.stdout)

    def test_move_keeps_the_latch_open_and_drains_replies(self) -> None:
        res, wire = self.serial("serial-a", "move", "--axis", "5", "--duration", "0.5")
        self.assertEqual(wire[:3], ["G 0 100 40 50 50 0 100", "A 5 32767", "P 0"])
        self.assertEqual(set(wire[3:]), {"A 5 32767"})
        self.assertGreaterEqual(len(wire[3:]), 4, "150 ms without a frame latches the axis")
        self.assertIn("UNREAD 0", res.stdout, "undrained replies fill the USB endpoint and hang the board")

    def test_interrupted_move_parks(self) -> None:
        with subprocess.Popen([sys.executable, "-B", str(TOOLS / "udp_rig_test.py"), "serial-a", "--port", "fake", "move",
                               "--duration", "20"], stdout=subprocess.PIPE, text=True, env=hw_guard.child_env({**os.environ, **self.env})) as proc:
            self.addCleanup(proc.kill)
            for line in proc.stdout:
                if "P 0" in line:
                    break
            proc.send_signal(signal.SIGINT)
            rest = proc.stdout.read()
            self.assertEqual(proc.wait(10.0), 0)
        self.assertEqual(self.wire(rest)[-3:], ["P 2"] * 3)

    def test_unsafe_serial_a_commands_never_open_the_port(self) -> None:
        for args, reason in ((("p3",), "--confirm-parked"), (("p3", "--confirm-parked", "--vel", "40"), "--vel"),
                             (("p3", "--confirm-parked", "--travel", "19"), "--travel"), (("move", "--vel", "99"), "--vel"),
                             (("move", "--axis", "0"), "--axis"), (("move", "--axis", "7"), "--axis"),
                             (("move", "--u16", "65536"), "--u16"), (("move", "--u16=-1"), "--u16"), (("c8", "--baud", "0"), "--baud")):
            with self.subTest(args=args):
                res = call_main(udp_rig_test, "serial-a", "--port", "fake", *args)
                self.assertEqual(res.returncode, 2)
                self.assertIn(reason, res.stderr)

    def test_track_b_status_only_reads_and_move_stays_in_travel(self) -> None:
        res, wire = self.serial("serial-b", "status")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(wire and all(line.startswith("r ") for line in wire), wire)
        self.assertIn("OPEN fake 115200", res.stdout)
        for motor, turns, expected in (("0", "0", "p 0 0.000"), ("1", "34", "p 1 34.000")):
            self.assertEqual(self.serial("serial-b", "move", "--motor", motor, "--turns", turns)[1], [expected])
        for option, value in (("--turns", "34.01"), ("--turns", "-0.01"), ("--turns", "nan"), ("--turns", "inf"), ("--motor", "2")):
            with self.subTest(option=option, value=value):
                res = call_main(udp_rig_test, "serial-b", "--port", "fake", "move", f"{option}={value}")
                self.assertEqual(res.returncode, 2)
                self.assertIn(option, res.stderr)

    def test_dry_run_never_opens_the_port(self) -> None:
        for mode, action in (("serial-a", "p3"), ("serial-a", "move"), ("serial-b", "move")):
            res, _ = self.serial(mode, action, "--dry-run", port="/dev/cu.usbmodem1")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertNotIn("OPEN", res.stdout)

    def test_no_hardware_refuses_usb_ports_and_links_to_them(self) -> None:
        link = self.tmp / "innocent"
        link.symlink_to("/dev/cu.usbmodem1")
        for port in ("/dev/cu.usbmodem1", "/dev/tty.usbmodem1", str(link)):
            with self.subTest(port=port):
                res, _ = self.serial("serial-a", "c8", port=port)
                self.assertEqual(res.returncode, 2)
                self.assertIn("while INSECTA_NO_HARDWARE=1", res.stderr)
                self.assertNotIn("OPEN", res.stdout)

    def test_unplugged_port_is_a_clean_error(self) -> None:
        res, _ = self.serial("serial-a", "c8", port="unplugged")
        self.assertEqual(res.returncode, 1)
        self.assertRegex(res.stderr, r"\AError: .*could not open port.*\n\Z")


class TestTrackAConfigure(TempDirTest):
    def setUp(self) -> None:
        super().setUp()
        (self.tmp / "odrive.py").write_text(FAKE_ODRIVE)
        self.cfg = TRACK_A / "board12-unified.json"

    def run_cfg(self, *args: str, board: str = "12", on_board: Path | None = None, mode: str = "", stuck: str = "",
                serial: str = "") -> tuple[subprocess.CompletedProcess[str], list[str]]:
        """Returns the result and the save/reboot calls. `self.writes` holds every attribute write, `self.slept` the waits."""
        calls = self.tmp / "calls"
        calls.write_text("")
        res = run_tool("track_a_configure.py", "--board", board, *args, env={
            "PYTHONPATH": str(self.tmp), "FAKE_CFG": str(on_board or self.cfg), "FAKE_SERIAL": serial or SERIALS[board],
            "FAKE_CALLS": str(calls), "FAKE_MODE": mode, "FAKE_STUCK": stuck})
        log = calls.read_text().splitlines()
        self.writes = [line[4:] for line in log if line.startswith("set ")]
        self.slept = sum(float(line[6:]) for line in log if line.startswith("slept "))
        return res, [line for line in log if line in ("save", "reboot")]

    def write_config(self, data: Any) -> Path:
        path = self.tmp / "config.json"
        path.write_text(json.dumps(data))
        return path

    def assert_refused(self, res: subprocess.CompletedProcess[str], calls: list[str], reason: str, code: int = 2) -> None:
        self.assertEqual((res.returncode, calls), (code, []), res.stdout + res.stderr)
        self.assertEqual(self.writes, [], "a refusal must not touch the board")
        self.assertIn(reason, res.stdout + res.stderr)
        self.assertNotIn("Traceback", res.stderr)

    def test_matching_config_saves_and_verifies(self) -> None:
        res, calls = self.run_cfg("--config", str(self.cfg), "--save")
        self.assertEqual((res.returncode, calls), (0, ["save", "reboot"]), res.stdout + res.stderr)
        self.assertFalse([w for w in self.writes if "_insecta_meta" in w])
        self.assertIn(".axis0.controller.config.trav_upper_lim 140000.0", self.writes)
        self.assertLess(self.slept, 10.0, "no blanket wait for the 24 s boot homing")

    def test_metadata_is_stripped_at_every_level(self) -> None:
        self.assertEqual(track_a.strip_meta({"_insecta_meta": {"a": 1}, "x": {"_note": 1, "y": {"_z": 2, "k": 3}}}), {"x": {"y": {"k": 3}}})

    def test_every_config_fits_only_its_own_board(self) -> None:
        for path in sorted(TRACK_A.glob("*.json")):
            for board in SERIALS:
                with self.subTest(config=path.name, board=board):
                    clean, error = track_a.validate_config(json.loads(path.read_text()), board, path)
                    own = path.name.startswith(f"board{board}")
                    self.assertEqual((clean is not None, error is None), (own, own), error)

    def test_force_never_overrides_a_hardware_limit(self) -> None:
        good = json.loads(self.cfg.read_text())
        bad = [("config.dc_bus_overvoltage_trip_level", 25.0), ("config.dc_bus_overvoltage_trip_level", True)]
        for axis in ("axis0", "axis1"):
            bad += [(f"{axis}.controller.config.drive_id", 121), (f"{axis}.motor.config.pole_pairs", 7),
                    (f"{axis}.encoder.config.cpr", 8192), (f"{axis}.controller.config.trav_upper_lim", 140001.0),
                    (f"{axis}.controller.config.trav_upper_lim", -1.0)]
        bad += [
            ("_insecta_meta.board", "56"),
            ("_insecta_meta.schema_version", 2),
            ("axis0.requested_state", 8),
            ("axis1.controller.pos_setpoint", 10000.0),
        ]
        for path, value in bad:
            with self.subTest(path=path, value=value):
                res, calls = self.run_cfg("--config", str(self.write_config(with_value(good, path, value))), "--save", "--force")
                self.assert_refused(res, calls, path.rsplit(".", 1)[-1])
        res, calls = self.run_cfg("--config", str(self.cfg), "--save", "--force", serial=SERIALS["34"])
        self.assert_refused(res, calls, "Connected serial")

    def test_mislabeled_archive_is_refused_even_with_force(self) -> None:
        archive = ROOT / "odrive/axis3-4.json"
        self.assertEqual(json.loads(archive.read_text())["axis0"]["controller"]["config"]["drive_id"], 120, "the label that lies")
        with_ov = self.write_config(with_value(json.loads(archive.read_text()), "config.dc_bus_overvoltage_trip_level", 25.92))
        for path in (archive, with_ov):
            res, calls = self.run_cfg("--config", str(path), "--save", "--force")
            self.assert_refused(res, calls, "matches Board 34")

    def test_unreadable_configs_are_clean_errors(self) -> None:
        text = self.cfg.read_text()
        cases = {"truncated": text[:-20].encode(), "not_utf8": b"\xff\xfe{}", "list": b"[]", "empty": b"",
                 "infinite": text.replace('"vel_limit": 204800.0', '"vel_limit": Infinity').encode(),
                 "nan": text.replace('"vel_limit": 204800.0', '"vel_limit": NaN').encode(),
                 "overflow": text.replace('"vel_limit": 204800.0', '"vel_limit": 1e999').encode(),
                 "beyond_float32": text.replace('"vel_limit": 204800.0', '"vel_limit": 1e39').encode(),
                 "huge_int": text.replace('"vel_limit": 204800.0', f'"vel_limit": {10**400}').encode()}
        for name, raw in cases.items():
            with self.subTest(name=name):
                path = self.tmp / f"{name}.json"
                path.write_bytes(raw)
                res, calls = self.run_cfg("--config", str(path), "--save")
                self.assert_refused(res, calls, f"{name}.json")
        res, calls = self.run_cfg("--config", str(self.tmp / "absent.json"), "--save")
        self.assert_refused(res, calls, "absent.json")

    def test_missing_board_and_bad_arguments_are_clean_errors(self) -> None:
        res, calls = self.run_cfg(mode="absent")
        self.assert_refused(res, calls, "No ODrive found", code=1)
        res, calls = self.run_cfg("--save")
        self.assert_refused(res, calls, "refusing bare --save")
        res, calls = self.run_cfg("--safe-idle-boot", "--enable-startup")
        self.assert_refused(res, calls, "not allowed with")
        for timeout in ("nan", "inf", "0", "-1"):
            res, calls = self.run_cfg(f"--timeout={timeout}")
            self.assert_refused(res, calls, "--timeout")

    def test_calibrated_axis_6_is_overwritten_only_with_force(self) -> None:
        config = TRACK_A / "board56-axis5-calibrated.json"
        calibrated = json.loads(config.read_text())
        for path, value in (("encoder.config.offset", -3638), ("encoder.config.offset_float", 0.336312),
                            ("encoder.config.pre_calibrated", True), ("motor.config.pre_calibrated", True),
                            ("motor.config.phase_resistance", 0.0293), ("motor.config.phase_inductance", 87.87e-6)):
            calibrated = with_value(calibrated, f"axis1.{path}", value)
        on_board = self.tmp / "on_board.json"
        on_board.write_text(json.dumps(calibrated))
        args = ("--config", str(config), "--save")
        res, calls = self.run_cfg(*args, board="56", on_board=on_board)
        self.assert_refused(res, calls, "Axis 6) is already calibrated")
        res, calls = self.run_cfg("--config", str(on_board), "--save", board="56", on_board=on_board)
        self.assertEqual((res.returncode, calls), (0, ["save", "reboot"]), "the same calibration is not an overwrite")
        res, calls = self.run_cfg(*args, "--force", board="56", on_board=on_board)
        self.assertEqual((res.returncode, calls), (0, ["save", "reboot"]), res.stdout)
        self.assertIn(".axis1.encoder.config.offset 0", self.writes)

    def test_startup_is_refused_on_an_uncalibrated_axis(self) -> None:
        for mode, reason in (("axis0_motor_uncalibrated", "axis0 is not ready (motor.is_calibrated"),
                             ("axis1_motor_uncalibrated", "axis1 is not ready (motor.is_calibrated"),
                             ("axis1_encoder_not_ready", "axis1 is not ready (encoder.is_ready")):
            with self.subTest(mode=mode):
                res, calls = self.run_cfg("--enable-startup", "--save", "--force", mode=mode)
                self.assert_refused(res, calls, reason)
        for part in ("motor", "encoder"):
            with self.subTest(not_kept=part):
                field = f"{part}.config.pre_calibrated"
                not_kept = self.write_config(with_value(json.loads(self.cfg.read_text()), f"axis1.{field}", False))
                res, calls = self.run_cfg("--config", str(not_kept), "--enable-startup", "--save")
                self.assert_refused(res, calls, f"axis1 is not ready ({field}")

    def test_unsaved_write_says_so(self) -> None:
        res, calls = self.run_cfg("--enable-startup")
        self.assertEqual((res.returncode, calls), (0, []), res.stdout)
        self.assertIn("NOT SAVED", res.stdout)

    def test_failed_save_is_an_error_and_does_not_reboot(self) -> None:
        res, calls = self.run_cfg("--config", str(self.cfg), "--save", mode="save_fails")
        self.assertEqual((res.returncode, calls), (1, ["save"]), res.stdout)

    def test_config_missing_after_reboot_is_an_error(self) -> None:
        for mode, reason in (("no_reboot", "never rebooted"), ("no_nvm", "factory defaults"), ("gone", "did not reconnect"),
                             ("reverts", "axis1.controller.config.vel_limit"), ("homing,reverts", "axis1.controller.config.vel_limit"),
                             ("homing_early", "control_mode")):
            with self.subTest(mode=mode):
                res, _ = self.run_cfg("--config", str(self.cfg), "--save", mode=mode)
                self.assertEqual(res.returncode, 1, res.stdout)
                self.assertIn(reason, res.stdout.split("AFTER REBOOT")[-1])

    def test_boot_homing_is_tolerated_only_after_24_s_with_startup_on(self) -> None:
        res, _ = self.run_cfg("--config", str(self.cfg), "--save", mode="homing")
        self.assertEqual(res.returncode, 0, res.stdout)
        self.assertIn("dead_timer shift tolerated", res.stdout)
        res, _ = self.run_cfg("--config", str(self.cfg), "--safe-idle-boot", "--save", mode="homing")
        self.assertEqual(res.returncode, 1, "an idle board never homes, so the shift means bad flash")

    def test_index_test_ends_idle_whatever_happens(self) -> None:
        res, calls = self.run_cfg("--config", str(self.cfg), "--test-index", "both", "--save")
        self.assertEqual((res.returncode, calls), (0, ["save", "reboot"]), res.stdout)
        states = [w.split()[-1] for w in self.writes if w.startswith(".axis1.requested_state")]
        self.assertEqual(states, ["1", "6", "8", "1", "1"])
        for mode, reason, last in (("index_hangs", "timed out", "1"), ("index_fails", "did not succeed", "6"),
                                   ("loop_fails", "closed-loop verification failed", "1")):
            with self.subTest(mode=mode):
                res, calls = self.run_cfg("--config", str(self.cfg), "--test-index", "axis1", "--save", mode=mode)
                self.assertEqual((res.returncode, calls), (1, []), res.stdout)
                self.assertIn(reason, res.stdout)
                self.assertEqual([w for w in self.writes if "requested_state" in w][-1], f".axis1.requested_state {last}")

    def test_readback_is_strict_about_missing_fields_and_types(self) -> None:
        def count(want: Any, **board: Any) -> int:
            return len(track_a.find_mismatches(SimpleNamespace(**board), {"v": want}))

        self.assertEqual(count(None), 1, "a missing field")
        self.assertEqual((count(1.0, v=True), count(1, v=True)), (1, 1), "True is not 1")
        self.assertEqual((count(0.1, v=0.1000000015), count(2.0, v=2)), (0, 0), "the board stores float32")
        self.assertEqual((count(139999.0, v=140000.0), count(139999, v=140000)), (1, 1))

    def test_field_that_does_not_stick_blocks_save(self) -> None:
        res, calls = self.run_cfg("--config", str(self.cfg), "--save", stuck=".axis0.controller.config.vel_limit")
        self.assertEqual((res.returncode, calls), (1, []), res.stdout)
        self.assertIn("axis0.controller.config.vel_limit", res.stdout)

    def test_unknown_field_blocks_save(self) -> None:
        path = self.write_config(with_value(json.loads(self.cfg.read_text()), "axis0.config.no_such_field", 1))
        res, calls = self.run_cfg("--config", str(path), "--save")
        self.assertEqual((res.returncode, calls), (1, []), res.stdout)
        self.assertIn("no_such_field", res.stdout)

    def test_safe_idle_boot_works_without_config(self) -> None:
        res, calls = self.run_cfg("--safe-idle-boot", "--save")
        self.assertEqual((res.returncode, calls), (0, ["save", "reboot"]), res.stdout + res.stderr)
        self.assertEqual(res.stdout.split("AFTER REBOOT")[1].count("idx=False cl=False mcal=False ecal=False"), 2)


class TestProbeOdrive(TempDirTest):
    BOARD = {"serial_number": int(SERIALS["56"], 16), "vbus_voltage": 21.4567, "axis0": {"error": 64, "motor": {}}, "axis1": {"error": 0}}

    def probe(self, board: Any, *args: str) -> subprocess.CompletedProcess[str]:
        (self.tmp / "odrive.py").write_text(FAKE_PROBE_ODRIVE)
        return run_tool("probe_odrive.py", *args, env={"PYTHONPATH": str(self.tmp), "FAKE_BOARD": json.dumps(board)})

    def test_reports_what_the_board_has(self) -> None:
        res = self.probe(self.BOARD, "--timeout", "7")
        self.assertEqual(res.returncode, 0, res.stderr)
        for part in ("TIMEOUT 7.0", "(0x0000207835843056)", "21.457 V", "axis.error=0x40"):
            self.assertIn(part, res.stdout)

    def test_missing_fields_print_as_not_available(self) -> None:
        for missing in ("vbus_voltage", "axis0", "axis1", "serial_number"):
            with self.subTest(missing=missing):
                res = self.probe({k: v for k, v in self.BOARD.items() if k != missing})
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertRegex(res.stdout, rf"{missing}\W+(<n/a>|0 )")

    def test_no_board_exits_1(self) -> None:
        res = self.probe(None)
        self.assertEqual((res.returncode, res.stderr), (1, ""))

    def test_bad_timeouts_never_search(self) -> None:
        for bad in ("nan", "inf", "0", "-1"):
            res = self.probe(self.BOARD, f"--timeout={bad}")
            self.assertEqual((res.returncode, res.stdout), (2, ""))


class TestRealOdriveIsRefused(unittest.TestCase):
    def test_an_installed_odrive_package_is_never_searched(self) -> None:
        search = mock.Mock(return_value=None)
        installed = SimpleNamespace(__file__="/opt/venv/site-packages/odrive/__init__.py", find_any=search)
        for tool, argv in ((track_a, ["tool", "--board", "12"]), (probe_odrive, ["tool"])):
            out = io.StringIO()
            with self.subTest(tool=tool.__name__), mock.patch.dict(sys.modules, odrive=installed), mock.patch.object(sys, "argv", argv), \
                    mock.patch.dict(os.environ, INSECTA_NO_HARDWARE="1"), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                self.assertEqual(tool.main(), 2)
            self.assertIn("Refusing real odrive.find_any()", out.getvalue())
        search.assert_not_called()


class TestProbeEthBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.sockets: list[socket.socket] = []
        real_socket = socket.socket

        self.sent: list[tuple[bytes, int]] = []

        class Recorder(real_socket):
            def sendto(sock, data: bytes, address: tuple[str, int]) -> int:
                self.sent.append((data, address[1]))
                return super().sendto(data, (address[0], port))

        def track(*args: Any) -> socket.socket:
            self.sockets.append(Recorder(*args))
            return self.sockets[-1]

        self.bridge = real_socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.bridge.bind(("127.0.0.1", 0))
        self.bridge.settimeout(1.0)
        self.addCleanup(self.bridge.close)
        port = self.bridge.getsockname()[1]
        for patch in (mock.patch.object(probe_eth_bridge, "BROADCAST_DESTS", ("127.0.0.1",)),
                      mock.patch.object(probe_eth_bridge, "PROBES", [(label, port, raw) for label, _, raw in probe_eth_bridge.PROBES]),
                      mock.patch.object(probe_eth_bridge.socket, "socket", track)):
            patch.start()
            self.addCleanup(patch.stop)

    def run_main(self, *args: str, **env: str) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["probe", "--bind-ip", "127.0.0.1", "--timeout", "0.05", *args]), \
                mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = probe_eth_bridge.main()
        self.assertTrue(self.sockets)
        self.assertEqual([s.fileno() for s in self.sockets], [-1] * len(self.sockets), "every socket must be closed")
        return code, out.getvalue()

    def test_sends_only_discovery_frames(self) -> None:
        code, out = self.run_main()
        self.assertEqual(code, 0, out)
        discovery = [bytes.fromhex("55aa5500258003a8"), bytes.fromhex("ff010102"), b"HF-A11ASSISTHREAD", b"www.usr.cn"]
        self.assertEqual([data for data, _ in self.sent], discovery)
        self.sent.clear()
        self.assertEqual(self.run_main("--send-c8")[0], 0)
        self.assertEqual([data for data, _ in self.sent[:4]], discovery)
        self.assertEqual(self.sent[4:], [(b"c8\r", 20108)], "the only frame the boards may see is the read-only query")

    def test_replies_are_printed_with_their_sender(self) -> None:
        def answer() -> None:
            data, sender = self.bridge.recvfrom(2048)
            self.bridge.sendto(b"USR-TCP232-T2 " + data, sender)

        bridge = threading.Thread(target=answer)
        bridge.start()
        code, out = self.run_main("--timeout", "0.5")
        bridge.join()
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"\[REPLY\] USR-M0/T2/K2 .*ascii=b'USR-TCP232-T2 ")

    def test_unusable_bind_address_closes_the_socket(self) -> None:
        code, out = self.run_main("--bind-ip", "192.0.2.1")
        self.assertEqual(code, 2)
        self.assertEqual(len(self.sockets), 1, out)

    @unittest.skipUnless(sys.platform == "darwin", "IP_BOUND_IF exists only on macOS")
    def test_unknown_interface_is_a_clean_error(self) -> None:
        code, out = self.run_main("--iface", "nope9")
        self.assertEqual(code, 2)
        self.assertIn("nope9", out)

    def test_arp_failure_does_not_lose_the_probe_result(self) -> None:
        loopback = "lo0" if sys.platform == "darwin" else "lo"
        with tempfile.TemporaryDirectory() as empty:
            code, out = self.run_main("--iface", loopback, PATH=empty)
            self.assertEqual(code, 0, out)
            self.assertIn("[warn] arp", out)
            arp = Path(empty) / "arp"
            arp.write_text("#!/bin/sh\necho 'arp: no entries' >&2\nexit 1\n")
            arp.chmod(0o755)
            code, out = self.run_main("--iface", loopback, PATH=empty)
            self.assertEqual(code, 0, out)
            self.assertIn("arp: no entries", out)


class TestProbeEthBridgeCommandLine(unittest.TestCase):
    def test_no_hardware_refuses_to_broadcast(self) -> None:
        res = run_tool("probe_eth_bridge.py", "--timeout", "0.05", "--send-c8")
        self.assertEqual(res.returncode, 2)
        self.assertIn("while INSECTA_NO_HARDWARE=1", res.stderr)

    def test_bad_timeouts_send_nothing(self) -> None:
        for bad in ("nan", "inf", "0", "-1", "soon"):
            res = run_tool("probe_eth_bridge.py", f"--timeout={bad}")
            self.assertEqual((res.returncode, res.stdout), (2, ""))
            self.assertIn("--timeout", res.stderr)


class TestAuditBoardDumps(TempDirTest):
    NVM_RECORD = 0x0E1680
    CONTROLLERS = {"axis0": 0x180, "axis1": 0x1E8}
    LOCK, SERIAL = 0x02181A, 0x0219A0

    def setUp(self) -> None:
        super().setUp()
        self.raw = FULL_DUMP.read_bytes()

    def dump(self, name: str, changes: dict[int, bytes] | None = None, size: int | None = None) -> Path:
        data = bytearray(self.raw)
        for offset, value in (changes or {}).items():
            data[offset : offset + len(value)] = value
        path = self.tmp / f"{name}.bin"
        path.write_bytes(data[:size])
        return path

    def audit(self, *dumps: Path) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
        out = self.tmp / "audit.json"
        out.unlink(missing_ok=True)
        res = run_tool("audit_board_dumps.py", *map(str, dumps), "--json-out", str(out))
        self.assertNotIn("Traceback", res.stderr)
        return res, strict_json(out.read_text())

    def test_decodes_the_real_board_56_record(self) -> None:
        res, [info] = self.audit(FULL_DUMP)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual((info["lock_status"], info["hardcoded_serial_hex"]), ("LOCKED (beq.n)", "0x0000207835843056"))
        record = info["nvm"]["sector11"]
        self.assertEqual(record["latest_offset"], f"0x{self.NVM_RECORD:06x}")
        axes = [record["decoded"][axis] for axis in ("axis0", "axis1")]
        self.assertEqual([a["encoder"]["offset"] for a in axes], [4077, -3638])
        self.assertEqual([round(a["motor"]["phase_resistance"], 5) for a in axes], [0.03147, 0.02930])
        self.assertEqual([round(a["motor"]["phase_inductance"] * 1e6, 2) for a in axes], [89.34, 87.87])
        for axis in axes:
            controller = axis["controller"]
            self.assertEqual((controller["drive_id"], controller["trav_upper_lim"], controller["vel_limit"]), (122, 177000.0, 10000.0))

    def test_each_controller_flag_sits_at_its_disassembled_offset(self) -> None:
        flags = {0x60: "deadstop_calibrate", 0x62: "charge_pump_enable", 0x63: "duty_cycle_limiter", 0x64: "setpoints_in_cpr",
                 0x65: "enable_current_vel_limit"}
        archive = json.loads((ROOT / "odrive/axis1-2.json").read_text())["axis0"]["controller"]["config"]
        names, dumps = [], [FULL_DUMP]
        for axis, controller in self.CONTROLLERS.items():
            for offset in range(0x60, 0x66):
                address = self.NVM_RECORD + controller + offset
                names.append((axis, flags.get(offset)))
                dumps.append(self.dump(f"{axis}_{offset:x}", {address: bytes([self.raw[address] ^ 1])}))
        _, infos = self.audit(*dumps)
        before, *after = [info["nvm"]["sector11"]["decoded"] for info in infos]
        for name in flags.values():
            self.assertEqual(before["axis0"]["controller"][name], archive[name], f"{name} must match odrivetool's own export")
        for (axis, flag), record in zip(names, after):
            with self.subTest(axis=axis, flag=flag):
                expected = with_value(before, f"{axis}.controller.{flag}", not before[axis]["controller"][flag]) if flag else before
                self.assertEqual(record, expected)

    def test_short_files_and_truncated_records_do_not_crash(self) -> None:
        for size in (0, 3, 4, 7, 8, 0x2D5FF):
            with self.subTest(size=size):
                res, [info] = self.audit(self.dump("short", size=size))
                self.assertEqual((res.returncode, info["size"]), (0, size))
                self.assertEqual((info["msp"] == "<truncated>", info["reset_handler"] == "<truncated>"), (size < 4, size < 8))
        tail = self.dump("tail", {0x0FFFC0: struct.pack("<f", 0.47)})
        res, [info] = self.audit(tail)
        self.assertEqual(info["nvm"]["sector11"]["decoded"], {"error": "truncated NVM record"})
        self.assertIn("ERROR - truncated NVM record", res.stdout)

    def test_lock_state_and_what_differs(self) -> None:
        unlocked = {self.LOCK: b"\x12\xe0"}
        serial = {self.SERIAL: struct.pack("<Q", 0x205135853056)}
        cases = [({}, "LOCKED (beq.n)", "byte-for-byte identical"), (unlocked, "UNLOCKED (b.n)", "ONLY the 0x02181a unlock branch differs"),
                 (serial, "LOCKED (beq.n)", "ONLY the 8-byte serial literal"), ({**unlocked, **serial}, "UNLOCKED (b.n)", "unlock branch and 8-byte serial"),
                 ({self.LOCK: b"\x00\xbf"}, "UNKNOWN", "[UNLOCK BRANCH]"), ({**unlocked, 0x100: b"\x00\x00"}, "UNLOCKED (b.n)", None)]
        for changes, lock, verdict in cases:
            with self.subTest(verdict=verdict):
                res, infos = self.audit(FULL_DUMP, self.dump("other", changes))
                self.assertEqual((res.returncode, infos[1]["lock_status"]), (0, lock))
                self.assertIn(verdict or "CODE DIFF", res.stdout)
                self.assertEqual("[VERIFIED]" in res.stdout, verdict is not None)

    def test_truncated_dump_is_not_reported_identical(self) -> None:
        res, _ = self.audit(FULL_DUMP, self.dump("short", size=0x10000))
        self.assertNotIn("byte-for-byte identical", res.stdout)
        self.assertEqual(res.returncode, 1, res.stderr)

    def test_unrepresentable_audit_keeps_the_previous_file(self) -> None:
        out = self.tmp / "audit.json"
        out.write_text("previous")
        nan = self.dump("nan", {self.NVM_RECORD + 0x180 + 0x04: struct.pack("<f", float("nan"))})
        res = run_tool("audit_board_dumps.py", str(nan), "--json-out", str(out))
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual((out.read_text(), self.files()), ("previous", ["audit.json", "nan.bin"]))


class TestPatchInsectaFw(TempDirTest):
    def patch(self, *args: str, path: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {} if path is None else {"PATH": path}
        return run_tool("patch_insecta_fw.py", *args, env=env)

    def toolchain(self, disassembly: str) -> str:
        folder = self.tmp / "bin"
        folder.mkdir(exist_ok=True)
        objdump = folder / "arm-none-eabi-objdump"
        objdump.write_text(f"#!/bin/sh\nprintf '%s\\n' '{disassembly}'\n")
        objdump.chmod(0o755)
        return str(folder)

    def test_unlock_changes_only_the_branch_and_drops_calibration(self) -> None:
        out = self.tmp / "unlocked.bin"
        res = self.patch("--unlock", "--out", str(out), "--skip-disasm-check")
        self.assertEqual(res.returncode, 0, res.stderr)
        expected = bytearray(FULL_DUMP.read_bytes()[:0x2D600])
        self.assertEqual(expected[0x2181A:0x2181C], b"\x12\xd0")
        expected[0x2181A:0x2181C] = b"\x12\xe0"
        self.assertEqual(out.read_bytes(), expected)
        self.assertEqual(out.read_bytes(), UNLOCKED_BIN.read_bytes(), "the committed image no longer matches the tool")

    def test_serial_is_patched_and_the_lock_stays(self) -> None:
        out = self.tmp / "board12.bin"
        for text in ("0x205135853056", "205135853056", str(0x205135853056)):
            res = self.patch("--serial", text, "--out", str(out), "--skip-disasm-check")
            self.assertEqual(res.returncode, 0, res.stderr)
            data = out.read_bytes()
            self.assertEqual(data[0x219A0:0x219A8], bytes.fromhex("5630853551200000"))
            self.assertEqual(data[0x2181A:0x2181C], b"\x12\xd0")
        self.assertRaises(ValueError, patcher.parse_serial, "0x1" + "0" * 16)

    @unittest.skipUnless(shutil.which("arm-none-eabi-objcopy") and shutil.which("arm-none-eabi-objdump"), "needs the ARM binutils")
    def test_hex_holds_the_same_image_at_the_flash_address(self) -> None:
        out = self.tmp / "image.bin"
        res = self.patch("--unlock", "--out", str(out))
        self.assertIn("Disassembly verified at 0x0802181a: b.n", res.stdout)
        image, base = bytearray(), 0
        for line in out.with_suffix(".hex").read_text().split():
            raw = bytes.fromhex(line[1:])
            self.assertEqual(sum(raw) & 0xFF, 0, line)
            count, address, kind = struct.unpack(">BHB", raw[:4])
            if kind == 4:
                base = int.from_bytes(raw[4:6], "big") << 16
            if kind == 0:
                self.assertEqual(base + address, 0x08000000 + len(image))
                image += raw[4 : 4 + count]
        self.assertEqual(image, out.read_bytes())

    def test_image_with_the_wrong_serial_is_never_published(self) -> None:
        code = patcher.load_and_verify_source(FULL_DUMP)
        with self.assertRaisesRegex(RuntimeError, "Serial verification failed"), contextlib.redirect_stdout(io.StringIO()):
            patcher.write_image(code, self.tmp / "image.bin", expect_unlocked=False, expected_serial=int(SERIALS["12"], 16), skip_disasm_check=True)
        self.assertEqual(self.files(), [])

    def test_wrong_source_is_refused(self) -> None:
        raw = FULL_DUMP.read_bytes()
        for name, data in (("code", b"\x01" + raw[1:]), ("calibration", raw[:-1] + b"\x00"), ("short", raw[:-1])):
            with self.subTest(changed=name):
                source = self.tmp / "source.bin"
                source.write_bytes(data)
                self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch", patcher.load_and_verify_source, source)
                res = self.patch("--unlock", "--input", str(source), "--out", str(self.tmp / "out.bin"), "--skip-disasm-check")
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(self.files(), ["source.bin"])

    def test_only_a_bin_file_is_written(self) -> None:
        victim = self.tmp / "firmware.hex"
        victim.write_text("precious")
        res = self.patch("--unlock", "--out", str(victim), "--skip-disasm-check")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual((victim.read_text(), self.files()), ("precious", ["firmware.hex"]))

    def test_unverified_image_is_never_published(self) -> None:
        out = self.tmp / "out" / "image.bin"
        out.parent.mkdir()
        out.write_text("previous")
        missing_tools = str(self.tmp)
        for path, reason in ((missing_tools, "objdump not found"), (self.toolchain("beq.n\t0x8021842"), "Disassembly check failed")):
            with self.subTest(reason=reason):
                res = self.patch("--unlock", "--out", str(out), path=path)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(reason, res.stderr)
                self.assertEqual((out.read_text(), self.files(out.parent)), ("previous", ["image.bin"]))
        self.assertEqual(self.patch("--unlock", "--out", str(out), path=self.toolchain("b.n\t0x8021842")).returncode, 0)

    def test_a_hex_from_an_earlier_image_does_not_survive(self) -> None:
        out = self.tmp / "image.bin"
        out.with_suffix(".hex").write_text("for another board")
        res = self.patch("--serial", SERIALS["12"], "--out", str(out), "--skip-disasm-check", path=str(self.tmp))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.files(), ["image.bin"], "flashing that .hex would brick the wrong board's lock")


FAKE_TOOLCHAIN = r"""#!/bin/sh
prev= src= out= map=
for arg in "$@"; do
  [ "$prev" = -o ] && out=$arg
  [ "$prev" = -c ] && src=$arg
  case "$arg" in -Wl,-Map=*) map=${arg#-Wl,-Map=} ;; esac
  prev=$arg
done
case "${0##*/}" in
  arm-none-eabi-gcc | arm-none-eabi-g++)
    echo "$*" >> "$FAKE_LOG"
    : > "$out"
    [ -z "$map" ] || : > "$map"
    [ "$src" != communication/ascii_protocol.cpp ] || /bin/cp "$src" MotorControl/controller.hpp fibre-cpp/print_utils.hpp "$FAKE_SOURCES" ;;
  arm-none-eabi-objcopy) : > "$prev" ;;
  arm-none-eabi-objdump) if [ "$1" = -d ]; then printf '%s\n' "$FAKE_CODE"; else printf ' 8001000 %s\n' "$FAKE_OTP"; fi ;;
  arm-none-eabi-nm) printf '%s\n' "$FAKE_SYMBOLS" ;;
  strings) printf '%s\n' "$FAKE_STRINGS" ;;
esac
"""

# Host stand-ins for the firmware types, so the patched C++ handlers run for real
CPP_HOST = r"""
#include <cmath>
#include <cstdio>
struct Controller {
  enum { CONTROL_MODE_POSITION_CONTROL = 3, INPUT_MODE_TRAP_TRAJ = 5 };
  struct { int control_mode = 0, input_mode = 0; float trav_upper_lim = 34.0f, trav_lower_lim = 0.0f, vel_limit = 1.0f; } config_;
  float input_pos_ = -777.0f, input_vel_ = 0.0f, input_torque_ = 0.0f;
  void input_pos_updated() {}
};
struct Axis {
  Controller controller_;
  struct { struct { float torque_lim = 1.0f; } config_; } motor_;
  void watchdog_feed() {}
};
static Axis axes[2];
constexpr unsigned AXIS_COUNT = 2;
struct AsciiProtocol {
  template <typename... Args> void respond(bool, const char*, Args...) {}
  void cmd_set_position(char*, bool);
  void cmd_set_position_wl(char*, bool);
  void cmd_set_trapezoid_trajectory(char*, bool);
};
"""
CPP_MAIN = r"""
int main() {
  char line[256];
  while (fgets(line, sizeof line, stdin)) {
    axes[1] = Axis();
    AsciiProtocol protocol;
    if (line[0] == 'p') protocol.cmd_set_position(line, false);
    if (line[0] == 'q') protocol.cmd_set_position_wl(line, false);
    if (line[0] == 't') protocol.cmd_set_trapezoid_trajectory(line, false);
    Controller& c = axes[1].controller_;
    bool finite = std::isfinite(c.input_vel_) && std::isfinite(c.input_torque_) && std::isfinite(c.config_.vel_limit)
      && std::isfinite(axes[1].motor_.config_.torque_lim);
    printf("%g %d\n", (double)c.input_pos_, finite);
  }
}
"""


class TestBuildOdrive056(TempDirTest):
    GOOD = {
        "FAKE_CODE": "08000100 <vbus_sense_adc_cb(unsigned int)>:\n 8000100: .word 0x3c113333\n\n08000200 <x>:\n 8000200: .word 0x42080000",
        "FAKE_OTP": "00000003 06180000",
        "FAKE_SYMBOLS": "08001000 D fake_otp",
        "FAKE_STRINGS": "trav_upper_lim\ntrav_lower_lim\ninvalid position",
    }

    def setUp(self) -> None:
        super().setUp()
        self.bin = self.tmp / "bin"
        self.sources = self.tmp / "sources"
        self.out = self.tmp / "out"
        for folder in (self.bin, self.sources, self.out):
            folder.mkdir()
        for name in builder.REQUIRED_TOOLS:
            (self.bin / name).write_text(FAKE_TOOLCHAIN)
            (self.bin / name).chmod(0o755)
        self.log = self.tmp / "compiler.log"

    @contextlib.contextmanager
    def toolchain(self, **changes: str) -> Iterator[None]:
        env = {**self.GOOD, **changes, "PATH": str(self.bin), "FAKE_LOG": str(self.log), "FAKE_SOURCES": str(self.sources)}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            yield

    def build(self, **changes: str) -> int:
        with self.toolchain(**changes), mock.patch.object(sys, "argv", ["build", "--out-dir", str(self.out)]):
            return builder.main()

    @staticmethod
    def archived_source(name: str) -> str:
        with zipfile.ZipFile(builder.ZIP_PATH) as archive:
            raw = archive.read("Odrive firmware/ODriveFirmware-0.5.6-MODIFIED-SRC.tar.gz")
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            return tar.extractfile(f"Firmware/{name}").read().decode()

    def test_build_from_the_real_archive_targets_24v(self) -> None:
        self.assertEqual(self.build(), 0)
        self.assertEqual([p.suffix for p in sorted(self.out.iterdir())], [".bin", ".elf", ".hex", ".map"])
        # Parallel compilers can interleave their log lines, so count flags over the whole log
        flags = Counter(re.findall(r"-DHW_VERSION_(\w+=\d+)", self.log.read_text()))
        self.assertEqual(set(flags), {"MAJOR=3", "MINOR=6", "VOLTAGE=24"})
        self.assertGreater(min(flags.values()), 90)
        self.assertEqual(len(set(flags.values())), 1, flags)
        header = (self.sources / "controller.hpp").read_text()
        self.assertEqual(re.findall(r"float trav_upper_lim = (.*);", header), ["34.0f"])
        self.assertIn("std::ostream& operator<<(std::ostream& stream, const HexArrayPrinter<T>&", (self.sources / "print_utils.hpp").read_text())

    def test_unsafe_elf_is_never_published(self) -> None:
        (self.out / "previous.bin").write_text("previous")
        wrong_voltage = self.GOOD["FAKE_CODE"].replace("0x3c113333", "0x3c7acccd")
        with self.assertRaisesRegex(RuntimeError, "SAFETY ABORT"):
            self.build(FAKE_CODE=wrong_voltage)
        self.assertEqual(self.files(self.out), ["previous.bin"])

    def test_elf_checks_each_reject_their_own_fault(self) -> None:
        code = self.GOOD["FAKE_CODE"]
        elf = self.tmp / "firmware.elf"
        faults = [
            ({"FAKE_CODE": code.replace("0x3c113333", "0x3c7acccd")}, "has_24v=False, has_56v=True"),
            ({"FAKE_CODE": code.replace("0x3c113333", "0x3c113333 0x3c7acccd")}, "has_24v=True, has_56v=True"),
            ({"FAKE_CODE": code.replace("0x3c113333", "0x0")}, "has_24v=False, has_56v=False"),
            ({"FAKE_CODE": code.replace("vbus_sense_adc_cb", "renamed")}, "Could not find vbus_sense_adc_cb"),
            ({"FAKE_CODE": code.replace("0x42080000", "0x42340000")}, "34.0f"),
            ({"FAKE_OTP": "00000003 06380000"}, "000000030638"),
            ({"FAKE_OTP": "00000003 05180000"}, "000000030518"),
            ({"FAKE_SYMBOLS": "08001000 D other"}, "fake_otp symbol missing"),
            *(({"FAKE_STRINGS": self.GOOD["FAKE_STRINGS"].replace(s, "")}, s) for s in ("trav_upper_lim", "trav_lower_lim", "invalid position")),
        ]
        with self.toolchain():
            builder.verify_24v_elf(elf)
        committed_bin = ROOT / "build/odrive-0.5.6-24v/ODriveFirmware_v3.6-24V-0.5.6-dragonfly.bin"
        if committed_bin.exists():
            raw_bin = committed_bin.read_bytes()
            for marker in (b"trav_upper_lim", b"trav_lower_lim", b"invalid position"):
                self.assertIn(marker, raw_bin, f"committed Track B firmware missing {marker!r}")
        for change, reason in faults:
            with self.subTest(reason=reason), self.toolchain(**change), self.assertRaisesRegex(RuntimeError, re.escape(reason)):
                builder.verify_24v_elf(elf)

    def test_missing_tool_stops_before_any_work(self) -> None:
        for name in ("arm-none-eabi-nm", "strings"):
            (self.bin / name).unlink()
            self.assertEqual(self.build(), 2)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.files(self.out), [])

    def test_changed_upstream_source_is_a_loud_error(self) -> None:
        source = self.archived_source("communication/ascii_protocol.cpp")
        path = self.tmp / "ascii_protocol.cpp"
        drifts = {"include": "#include <utils.hpp>\n", "(p)": "          pos_setpoint = axis.controller_.config_.trav_upper_lim;",
                  "(q)": "CONTROL_MODE_POSITION_CONTROL;\n        axis.controller_.input_pos_ = pos_setpoint;", "(t)": "input_pos_ = goal_point;"}
        for label, line in drifts.items():
            with self.subTest(label=label):
                self.assertEqual(source.count(line), 1)
                path.write_text(source.replace(line, "// moved"))
                with self.assertRaisesRegex(RuntimeError, re.escape(label)):
                    builder.patch_ascii_protocol(path)
                self.assertEqual(path.read_text(), source.replace(line, "// moved"), "a failed patch must write nothing")
        with contextlib.redirect_stdout(io.StringIO()):
            path.write_text(source)
            builder.patch_ascii_protocol(path)
        self.assertRaises(RuntimeError, builder.patch_ascii_protocol, path)

    def test_changed_print_utils_is_a_loud_error(self) -> None:
        files = {name: self.archived_source(name) for name in ("communication/ascii_protocol.cpp", "MotorControl/controller.hpp")}
        files["fibre-cpp/print_utils.hpp"] = "// upstream fixed it\n"
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w:gz") as tar:
            for name, text in files.items():
                member = tarfile.TarInfo(f"Firmware/{name}")
                member.size = len(text.encode())
                tar.addfile(member, io.BytesIO(text.encode()))
        archive = self.tmp / "source.zip"
        with zipfile.ZipFile(archive, "w") as packed:
            packed.writestr("Odrive firmware/ODriveFirmware-0.5.6-MODIFIED-SRC.tar.gz", raw.getvalue())
        with mock.patch.object(builder, "ZIP_PATH", archive), self.assertRaisesRegex(RuntimeError, "print_utils.hpp HexArrayPrinter"):
            self.build()

    @unittest.skipUnless(shutil.which("c++"), "needs a host C++ compiler")
    def test_patched_position_commands_clamp_and_refuse_non_finite_input(self) -> None:
        source = self.archived_source("communication/ascii_protocol.cpp")
        path = self.tmp / "ascii_protocol.cpp"
        path.write_text(source)
        with contextlib.redirect_stdout(io.StringIO()):
            builder.patch_ascii_protocol(path)
        cases = [(f"{cmd} 1 {value}", want) for cmd in "pqt" for value, want in (
            ("12.5", 12.5), ("0", 0), ("34", 34), ("34.5", 34), ("1e30", 34), ("-0.1", 0), ("-1e30", 0), ("nan", -777), ("inf", -777), ("-inf", -777))]
        cases += [(f"{cmd} 1 5 {rest}", -777) for cmd in "pq" for rest in ("nan", "inf", "1 nan", "1 -inf")]
        cases += [("p 1 5 2 3", 5), ("q 1 99 2 3", 34)]
        commands = "".join(f"{line}\n" for line, _ in cases)
        replies = self.run_handlers(path.read_text(), commands)
        for (line, want), reply in zip(cases, replies, strict=True):
            self.assertEqual(reply, f"{want:g} 1", line)

    def run_handlers(self, source: str, commands: str) -> list[str]:
        names = ("cmd_set_position", "cmd_set_position_wl", "cmd_set_trapezoid_trajectory")
        bodies = [re.search(rf"^void AsciiProtocol::{name}\(.*?^\}}", source, re.S | re.M)[0] for name in names]
        program = self.tmp / "handlers"
        subprocess.run(["c++", "-std=c++17", "-x", "c++", "-", "-o", str(program)], input=CPP_HOST + "\n".join(bodies) + CPP_MAIN,
                       text=True, check=True, capture_output=True)
        return subprocess.run([str(program)], input=commands, capture_output=True, text=True, check=True).stdout.splitlines()


class TestConfigs(TempDirTest):
    DRIVE_IDS = {"12": 120, "34": 121, "56": 122}
    STARTUP = ("startup_motor_calibration", "startup_encoder_offset_calibration", "startup_encoder_index_search",
               "startup_closed_loop_control")

    def assert_hardware(self, cfg: dict[str, Any], travel: float) -> None:
        for axis in ("axis0", "axis1"):
            self.assertEqual(nested(cfg, f"{axis}.motor.config.pole_pairs"), 4)
            self.assertEqual(nested(cfg, f"{axis}.encoder.config.cpr"), 4096)
            self.assertIs(nested(cfg, f"{axis}.encoder.config.use_index"), True)
            self.assertEqual(nested(cfg, f"{axis}.controller.config.trav_lower_lim"), 0.0)
            self.assertEqual(nested(cfg, f"{axis}.controller.config.trav_upper_lim"), travel)
            self.assertLessEqual(nested(cfg, f"{axis}.motor.config.current_lim"), 70.0)
            self.assertLessEqual(nested(cfg, f"{axis}.motor.config.calibration_current"), 36.0)
            calibrated = axis in cfg["_insecta_meta"]["calibrated_axes"]
            startup = [nested(cfg, f"{axis}.config.{flag}") for flag in self.STARTUP]
            self.assertEqual(startup, [False, False, calibrated, calibrated])
            for part in ("motor", "encoder"):
                self.assertIs(nested(cfg, f"{axis}.{part}.config.pre_calibrated"), calibrated)

    def assert_track_a(self, name: str, cfg: dict[str, Any]) -> None:
        board = name[5:7]
        self.assertEqual((cfg["_insecta_meta"]["schema_version"], cfg["_insecta_meta"]["board"]), (1, board))
        self.assert_hardware(cfg, 140000.0)
        self.assertEqual(cfg["config"]["dc_bus_overvoltage_trip_level"], 25.92)
        for axis in ("axis0", "axis1"):
            controller = cfg[axis]["controller"]["config"]
            self.assertEqual((controller["drive_id"], controller["pitch"], controller["dead_timer"]), (self.DRIVE_IDS[board], 15.0, 24000.0))
            self.assertTrue(controller["charge_pump_enable"])
            self.assertFalse(controller["deadstop_calibrate"])
            self.assertLessEqual(controller["vel_limit"], 50000.0 if "bench-safe" in name else 204800.0)

    def assert_track_b(self, name: str, cfg: dict[str, Any]) -> None:
        self.assertEqual(cfg["_insecta_meta"], {"schema_version": 1, "board": "track-b", "calibrated_axes": []})
        self.assert_hardware(cfg, 34.0)
        self.assertLessEqual(cfg["config"]["dc_bus_overvoltage_trip_level"], 28.0)
        for axis in ("axis0", "axis1"):
            self.assertFalse(cfg[axis]["config"]["startup_homing"], "no endstops are fitted")
            self.assertFalse(cfg[axis]["min_endstop"]["config"]["enabled"])
            if "bench-safe" not in name:
                continue
            self.assertLessEqual(cfg[axis]["config"]["calibration_lockin"]["current"], 36.0)
            self.assertLessEqual(cfg[axis]["config"]["general_lockin"]["current"], 36.0)
            self.assertLessEqual(cfg[axis]["trap_traj"]["config"]["vel_limit"], 20.0)
            self.assertIs(cfg[axis]["config"]["enable_watchdog"], True)
            self.assertGreater(cfg[axis]["config"]["watchdog_timeout"], 0.0)

    def test_every_committed_config_is_safe_for_this_hardware(self) -> None:
        paths = sorted(CONFIGS.rglob("*.json"))
        self.assertEqual({p.parent for p in paths}, {TRACK_A, TRACK_B})
        for path in paths:
            with self.subTest(config=path.name):
                check = self.assert_track_a if path.parent == TRACK_A else self.assert_track_b
                check(path.name, strict_json(path.read_text(encoding="utf-8")))

    def test_generator_reproduces_the_committed_configs(self) -> None:
        res = run_tool("generate_insecta_configs.py", "--out-dir", str(self.tmp))
        self.assertEqual(res.returncode, 0, res.stderr)
        generated = {p.relative_to(self.tmp): p.read_text() for p in self.tmp.rglob("*") if p.is_file()}
        committed = {p.relative_to(CONFIGS): p.read_text() for p in CONFIGS.rglob("*.json")}
        by_hand = committed.pop(Path("track-a-insecta-0.4.8/board56-axis5-calibrated.json"))
        self.assertTrue(by_hand)
        self.assertEqual(generated, committed)

    def test_calibration_comes_from_each_boards_own_archive(self) -> None:
        for board, archive in (("12", "axis1-2.json"), ("34", "axis3-4.json")):
            source = json.loads((ROOT / "odrive" / archive).read_text())
            for variant in ("unified", "bench-safe"):
                cfg = json.loads((TRACK_A / f"board{board}-{variant}.json").read_text())
                for axis in ("axis0", "axis1"):
                    for field in ("encoder.config.offset", "encoder.config.offset_float", "motor.config.direction",
                                  "motor.config.phase_resistance", "motor.config.phase_inductance"):
                        self.assertEqual(nested(cfg, f"{axis}.{field}"), nested(source, f"{axis}.{field}"), f"{board} {axis} {field}")

    def test_axis_5_calibration_matches_the_flash_dump(self) -> None:
        cfg = strict_json((TRACK_A / "board56-axis5-calibrated.json").read_text())
        self.assertEqual(cfg["_insecta_meta"], {"schema_version": 1, "board": "56", "calibrated_axes": ["axis0"]})
        self.assertEqual(nested(cfg, "axis0.encoder.config.offset_float"), 0.661172)
        record = FULL_DUMP.read_bytes()[0x0E1680:]
        offset, offset_float = struct.unpack_from("<if", record, 0x110 + 0x10)
        inductance, resistance = struct.unpack_from("<ff", record, 0x250 + 0x10)
        direction = struct.unpack_from("<i", record, 0x250 + 0x18)[0]
        self.assertEqual(nested(cfg, "axis0.encoder.config.offset"), offset)
        self.assertAlmostEqual(nested(cfg, "axis0.encoder.config.offset_float"), offset_float, places=6)
        self.assertEqual(nested(cfg, "axis0.motor.config.direction"), direction)
        self.assertAlmostEqual(nested(cfg, "axis0.motor.config.phase_resistance"), resistance, places=5)
        self.assertAlmostEqual(nested(cfg, "axis0.motor.config.phase_inductance") * 1e6, inductance * 1e6, places=2)


class TestFlyptProfile(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (ROOT / "build/profiles/DragonFly-TrackA-Safe.Mover").read_text(encoding="utf-8")
        self.root = ET.fromstring(self.text)

    def test_file_shape_flypt_accepts(self) -> None:
        self.assertNotIn("<!--", self.text)
        self.assertTrue(self.text.endswith("</FLYPT_MOVER>\n"))

    def test_nothing_connects_by_itself(self) -> None:
        kinds = [node.findtext("Type") for node in (*self.root.iter("SOURCE"), *self.root.iter("OUTPUT"))]
        self.assertIn("Mover.Sources.MMF.AssettoCorsa", kinds)
        self.assertEqual([node.text for node in self.root.iter("CHKAutoConnect")], ["False"] * len(kinds))

    def test_outputs_speak_the_native_protocol(self) -> None:
        outputs = {node.findtext("Type"): node.find("CONTROLS") for node in self.root.iter("OUTPUT")}
        self.assertEqual(set(outputs), {"Mover.Outputs.Serial", "Mover.Outputs.UDP"})
        for kind, controls in outputs.items():
            with self.subTest(output=kind):
                wire = {tag: controls.findtext(f"TXT{tag}String").replace("<13>", "\r") for tag in ("Start", "Send", "Stop")}
                self.assertEqual(wire["Start"].encode(), udp_rig_test.build_track_a_tuning() + b"P3\r")
                self.assertEqual(wire["Start"], "G 0 100 40 50 50 0 100\rP3\r")
                self.assertEqual(wire["Send"], "".join(f"A {i} <Axis{i}a>\r" for i in range(1, 7)))
                self.assertEqual(wire["Stop"], "P2\r")
                self.assertEqual(controls.findtext("NUDStartTime"), "10000", "P3 takes up to 8.94 s")
                self.assertLess(int(controls.findtext("NUDInterval")), 150, "150 ms of silence latches the axes")
        udp = outputs["Mover.Outputs.UDP"]
        self.assertEqual((udp.findtext("NUDPort"), [udp.findtext(f"NUDIP{i}") for i in range(1, 5)]), ("20108", ["255"] * 4))
        self.assertEqual(outputs["Mover.Outputs.Serial"].findtext("DDLBaudRate"), "460800")


if __name__ == "__main__":
    unittest.main(verbosity=2)
