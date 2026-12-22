"""CLI tool tests: real command lines against loopback UDP and fake odrive / pyserial modules. No hardware."""
from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
TRACK_A = ROOT / "build/configs/track-a-insecta-0.4.8"

FAKE_ODRIVE = '''
import json, os
CFG = json.load(open(os.environ["FAKE_CFG"]))
FAIL_SAVE = os.environ.get("FAKE_FAIL_SAVE") == "1"
STUCK = os.environ.get("FAKE_STUCK", "")
MODE = os.environ.get("FAKE_MODE", "")
NVM = {}
CALLS = open(os.environ["FAKE_CALLS"], "a")

class Node:
    def __init__(self, data, path=""):
        object.__setattr__(self, "_p", path)
        for k, v in data.items():
            object.__setattr__(self, k, Node(v, f"{path}.{k}") if isinstance(v, dict) else v)
    def __setattr__(self, k, v):
        if f"{self._p}.{k}" != STUCK:
            object.__setattr__(self, k, v)

def dump(node):
    return {k: dump(v) if isinstance(v, Node) else v for k, v in vars(node).items() if k != "_p"}

class Board(Node):
    def save_configuration(self):
        print("save", file=CALLS, flush=True)
        if FAIL_SAVE:
            raise OSError("flash write failed")
        NVM["data"] = dump(self)
    def reboot(self):
        print("reboot", file=CALLS, flush=True)
        if MODE == "no_reboot":
            NVM["data"] = dump(self)
            return
        if MODE == "no_nvm":
            NVM["data"]["user_config_loaded"] = False
        if MODE == "reverts":
            NVM["data"]["axis1"]["controller"]["config"]["vel_limit"] = 1.0
        NVM["data"]["system_stats"]["uptime"] = 900

def find_any(serial_number=None, timeout=None):
    if serial_number is not None and "data" in NVM:
        return Board(NVM["data"])
    base = json.loads(json.dumps(CFG))
    base.update(serial_number=int(os.environ["FAKE_SERIAL"], 16), hw_version_major=3, hw_version_minor=6,
                hw_version_variant=24, fw_version_major=0, fw_version_minor=4, fw_version_revision=8,
                fw_version_unreleased=1, vbus_voltage=21.4, user_config_loaded=True, system_stats={"uptime": 60000})
    for ax in ("axis0", "axis1"):
        base[ax].update(current_state=1, requested_state=1, error=0)
        base[ax]["motor"].update(error=0, is_calibrated=True)
        base[ax]["encoder"].update(error=0, is_ready=True, pos_estimate=0.0)
        base[ax]["config"].update(startup_closed_loop_control=True, startup_encoder_index_search=True)
        base[ax]["controller"]["config"]["vel_limit"] = 1.0
    return Board(base)
'''

FAKE_SERIAL = '''
class Serial:
    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def write(self, b): print("WIRE", repr(b), flush=True)
    def flush(self): pass
    def read_all(self): return b""
'''


def run_tool(name: str, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-B", str(TOOLS / name), *args], capture_output=True, text=True,
                          timeout=60, env={**os.environ, **(env or {})})


class TestUdpRigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rx.bind(("127.0.0.1", 0))
        self.rx.settimeout(0.3)
        self.addCleanup(self.rx.close)
        self.net = ("--host", "127.0.0.1", "--port", str(self.rx.getsockname()[1]))

    def received(self) -> list[str]:
        out = []
        while True:
            try:
                out.append(self.rx.recv(4096).decode())
            except socket.timeout:
                return out

    def test_udp_park_repeats_p2(self) -> None:
        self.assertEqual(run_tool("udp_rig_test.py", "udp", "p2", *self.net).returncode, 0)
        self.assertEqual(self.received(), ["P2\r"] * 3)

    def test_nudge_moves_only_the_named_axis(self) -> None:
        res = run_tool("udp_rig_test.py", "udp", "nudge", "--axis", "5", "--delta", "500", "--duration", "0.1",
                       "--at-center", *self.net)
        self.assertEqual(res.returncode, 0, res.stderr)
        axes = set(re.findall(r"A (\d) (\d+)", "".join(self.received())))
        self.assertEqual(axes, {("5", "33267")})

    def test_motion_requires_at_center_confirmation(self) -> None:
        for action in ("center", "nudge"):
            with self.subTest(action=action):
                self.assertEqual(run_tool("udp_rig_test.py", "udp", action, "--duration", "0.1", *self.net).returncode, 2)
                self.assertEqual(self.received(), [])

    def test_bad_duration_sends_nothing(self) -> None:
        for bad in ("nan", "-1", "0"):
            with self.subTest(duration=bad):
                res = run_tool("udp_rig_test.py", "udp", "center", "--at-center", f"--duration={bad}", *self.net)
                self.assertEqual((res.returncode, self.received()), (2, []))

    def test_interrupt_parks_with_repeated_p2(self) -> None:
        proc = subprocess.Popen([sys.executable, "-B", str(TOOLS / "udp_rig_test.py"), "udp", "center", "--at-center",
                                 "--duration", "20", *self.net], stdout=subprocess.DEVNULL)
        self.rx.settimeout(5.0)
        self.rx.recv(4096)
        proc.send_signal(signal.SIGINT)
        self.assertEqual(proc.wait(5.0), 0)
        self.rx.settimeout(0.3)
        self.assertEqual(self.received()[-3:], ["P2\r"] * 3)

    def test_serial_move_keeps_the_latch_open_and_park_repeats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "serial.py").write_text(FAKE_SERIAL)
            env = {"PYTHONPATH": tmp}
            move = run_tool("udp_rig_test.py", "serial-a", "--port", "fake", "move", "--axis", "5", "--duration", "0.5", env=env)
            park = run_tool("udp_rig_test.py", "serial-a", "--port", "fake", "p2", env=env)
        wire = re.findall(r"WIRE b'(.*?)\\r'", move.stdout)
        self.assertEqual(wire[1:3], ["A 5 32767", "P 0"])
        self.assertGreaterEqual(wire[3:].count("A 5 32767"), 5, move.stdout + move.stderr)
        self.assertEqual(re.findall(r"WIRE b'(.*?)\\r'", park.stdout), ["P 2"] * 3)


class TestTrackAConfigure(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "odrive.py").write_text(FAKE_ODRIVE)
        self.cfg = TRACK_A / "board12-unified.json"

    def run_cfg(self, *args: str, **env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        calls = self.tmp / "calls"
        calls.write_text("")
        res = run_tool("track_a_configure.py", "--board", "12", *args, env={
            "PYTHONPATH": str(self.tmp), "FAKE_CFG": str(self.cfg), "FAKE_SERIAL": "0x205135853056",
            "FAKE_CALLS": str(calls), **env})
        return res, calls.read_text().split()

    def test_matching_config_saves_and_verifies(self) -> None:
        res, calls = self.run_cfg("--config", str(self.cfg), "--save")
        self.assertEqual((res.returncode, calls), (0, ["save", "reboot"]), res.stdout + res.stderr)

    def test_other_boards_config_is_refused(self) -> None:
        res, calls = self.run_cfg("--config", str(TRACK_A / "board34-unified.json"), "--save")
        self.assertEqual((res.returncode, calls), (2, []), res.stdout)

    def test_failed_save_is_an_error_and_does_not_reboot(self) -> None:
        res, calls = self.run_cfg("--config", str(self.cfg), "--save", FAKE_FAIL_SAVE="1")
        self.assertEqual((res.returncode, calls), (1, ["save"]), res.stdout)

    def test_unsaved_write_says_so(self) -> None:
        res, calls = self.run_cfg("--enable-startup")
        self.assertEqual((res.returncode, calls), (0, []), res.stdout)
        self.assertIn("NOT SAVED", res.stdout)

    def test_config_missing_after_reboot_is_an_error(self) -> None:
        for mode, reason in (("no_reboot", "never rebooted"), ("no_nvm", "factory defaults"), ("reverts", "axis1.controller.config.vel_limit")):
            with self.subTest(mode=mode):
                res, _ = self.run_cfg("--config", str(self.cfg), "--save", FAKE_MODE=mode)
                self.assertEqual(res.returncode, 1, res.stdout)
                self.assertIn(reason, res.stdout)

    def test_readback_is_strict_about_missing_fields_and_types(self) -> None:
        code = ("from types import SimpleNamespace as N\nimport track_a_configure as t\n"
                "print([len(t.find_mismatches(*c)) for c in ((N(), {'endpoint': None}), (N(v=True), {'v': 1.0}), "
                "(N(v=True), {'v': 1}), (N(v=0.1000000015), {'v': 0.1}), (N(v=2), {'v': 2.0}), (N(v=140000.0), {'v': 139999.0}), (N(v=140000), {'v': 139999}))])")
        res = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True,
                             env={**os.environ, "PYTHONPATH": f"{self.tmp}:{TOOLS}", "FAKE_CFG": str(self.cfg),
                                  "FAKE_CALLS": str(self.tmp / "calls")})
        self.assertEqual(res.stdout.strip(), "[1, 1, 1, 0, 0, 1, 1]", res.stderr)

    def test_field_that_does_not_stick_blocks_save(self) -> None:
        res, calls = self.run_cfg("--config", str(self.cfg), "--save", FAKE_STUCK=".axis0.controller.config.vel_limit")
        self.assertEqual((res.returncode, calls), (1, []), res.stdout)
        self.assertIn("axis0.controller.config.vel_limit", res.stdout)

    def test_unknown_field_blocks_save(self) -> None:
        cfg = json.loads(self.cfg.read_text())
        cfg["axis0"]["config"]["no_such_field"] = 1
        path = self.tmp / "extra.json"
        path.write_text(json.dumps(cfg))
        res, calls = self.run_cfg("--config", str(path), "--save")
        self.assertEqual((res.returncode, calls), (1, []), res.stdout)

    def test_safe_idle_boot_works_without_config(self) -> None:
        res, calls = self.run_cfg("--safe-idle-boot", "--save")
        self.assertEqual((res.returncode, calls), (0, ["save", "reboot"]), res.stdout + res.stderr)
        self.assertEqual(res.stdout.split("AFTER REBOOT")[1].count("idx=False cl=False mcal=False ecal=False"), 2)

    def test_safe_idle_boot_conflicts_with_enable_startup(self) -> None:
        self.assertEqual(self.run_cfg("--safe-idle-boot", "--enable-startup")[0].returncode, 2)


class TestFirmwareTools(unittest.TestCase):
    def test_bare_12_digit_serial_is_hex(self) -> None:
        sys.path.insert(0, str(TOOLS))
        self.addCleanup(sys.path.remove, str(TOOLS))
        from patch_insecta_fw import parse_serial
        for text in ("207835843056", "0x207835843056", "35700666019926"):
            self.assertEqual(parse_serial(text), 0x207835843056, text)

    def test_truncated_dump_is_not_reported_identical(self) -> None:
        full = ROOT / "odrive/firmware-axis-56.bin"
        with tempfile.TemporaryDirectory() as tmp:
            short = Path(tmp) / "short.bin"
            short.write_bytes(full.read_bytes()[:0x10000])
            res = run_tool("audit_board_dumps.py", str(full), str(short))
        self.assertNotIn("byte-for-byte identical", res.stdout)
        self.assertEqual(res.returncode, 1, res.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
