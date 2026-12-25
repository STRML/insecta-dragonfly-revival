#!/usr/bin/env python3
"""Tests proving tests/hw_guard.py blocks real hardware in parent and child processes."""

from __future__ import annotations

import io
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import hw_guard  # noqa: E402

hw_guard.install()


class TestHardwareGuardParent(unittest.TestCase):
    def test_install_is_idempotent(self) -> None:
        first_open = os.open
        first_sendto = socket.socket.sendto
        first_popen = subprocess.Popen.__init__
        hw_guard.install()
        hw_guard.install()
        self.assertTrue(hw_guard.is_installed())
        self.assertIs(os.open, first_open)
        self.assertIs(socket.socket.sendto, first_sendto)
        self.assertIs(subprocess.Popen.__init__, first_popen)

    def test_blocks_serial_hardware_paths(self) -> None:
        for path in ("/dev/cu.usbmodem123", "/dev/tty.usbserial-0001", "/dev//cu.usbmodem99"):
            with self.subTest(path=path):
                with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
                    os.open(path, os.O_RDWR)
                with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
                    open(path, "rb")
                with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
                    io.open(path, "rb")

    def test_blocks_symlink_to_serial_device(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "sneaky"
            os.symlink("/dev/cu.usbmodem123", link)
            with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
                os.open(link, os.O_RDONLY)

    def test_allows_dev_null_pty_and_regular_files(self) -> None:
        fd = os.open("/dev/null", os.O_WRONLY)
        os.close(fd)
        master_fd, slave_fd = os.openpty()
        try:
            slave_path = os.ttyname(slave_fd)
            reopened = os.open(slave_path, os.O_RDWR | os.O_NOCTTY)
            os.close(reopened)
        finally:
            os.close(master_fd)
            os.close(slave_fd)
        with tempfile.NamedTemporaryFile() as tf:
            with open(tf.name, "wb") as fh:
                fh.write(b"ok")

    def test_blocks_non_loopback_sockets(self) -> None:
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        udp6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        self.addCleanup(udp.close)
        self.addCleanup(tcp.close)
        self.addCleanup(udp6.close)

        for target in (
            ("255.255.255.255", 20108),
            ("10.211.55.2", 20108),
            ("192.168.1.50", 20108),
            ("169.254.1.2", 20108),
            ("0.0.0.0", 20108),
        ):
            with self.subTest(sendto=target):
                with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
                    udp.sendto(b"P2\r", target)
            with self.subTest(connect=target):
                with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
                    tcp.connect(target)
            with self.subTest(connect_ex=target):
                with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
                    tcp.connect_ex(target)
            with self.subTest(bind=target):
                with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
                    udp.bind(target)

        with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
            udp.bind(("", 20108))
        with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
            udp6.sendto(b"P2\r", ("fe80::1", 20108))
        with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
            udp.sendmsg([b"P2\r"], [], 0, ("10.0.0.1", 20108))

    def test_allows_loopback_empty_ephemeral_and_socketpair(self) -> None:
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(rx.close)
        self.addCleanup(tx.close)
        rx.bind(("127.0.0.1", 0))
        rx.settimeout(0.5)
        port = rx.getsockname()[1]
        tx.bind(("", 0))
        tx.sendto(b"ping", ("127.0.0.1", port))
        self.assertEqual(rx.recv(64), b"ping")

        a, b = socket.socketpair()
        try:
            a.sendall(b"pair")
            self.assertEqual(b.recv(16), b"pair")
        finally:
            a.close()
            b.close()

        a4, b4 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        a4.close()
        b4.close()

    def test_blocks_legacy_odrive_venv_subprocess(self) -> None:
        fake_legacy = str(Path.home() / ".cache/insecta/odrive04-venv/bin/python3.11")
        with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
            subprocess.Popen([fake_legacy, "-c", "pass"])
        with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
            subprocess.run([fake_legacy, "-c", "pass"])
        with self.assertRaisesRegex(RuntimeError, "HARDWARE GUARD TRIPPED"):
            subprocess.Popen(["python3", "-c", "pass"], executable=fake_legacy)

    def test_child_env_preserves_and_prepends(self) -> None:
        base = {"PYTHONPATH": "/tmp/custom_path", "KEEP": "yes"}
        env = hw_guard.child_env(base)
        self.assertEqual(base["PYTHONPATH"], "/tmp/custom_path")
        self.assertEqual(env["INSECTA_NO_HARDWARE"], "1")
        self.assertEqual(env["KEEP"], "yes")
        parts = env["PYTHONPATH"].split(os.pathsep)
        self.assertEqual(parts[0], str(hw_guard.SITE_DIR))
        self.assertIn("/tmp/custom_path", parts)


class TestHardwareGuardChild(unittest.TestCase):
    def _run_child(self, code: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        base = dict(os.environ)
        if extra_env:
            base.update(extra_env)
        return subprocess.run(
            [sys.executable, "-B", "-c", code],
            capture_output=True,
            text=True,
            timeout=15,
            env=hw_guard.child_env(base),
        )

    def test_child_blocks_real_style_odrive_find_any(self) -> None:
        # Place a mock odrive.py inside the repo (outside tempfile.gettempdir()).
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            mod_dir = Path(td)
            (mod_dir / "odrive.py").write_text("def find_any(*a, **k):\n    return 'REAL_ODRIVE_ESCAPED'\n")
            res = self._run_child(
                "import odrive; odrive.find_any()",
                extra_env={"PYTHONPATH": str(mod_dir)},
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("HARDWARE GUARD TRIPPED", res.stderr)

    def test_child_allows_tempdir_and_marked_fake_odrive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "odrive.py").write_text("def find_any(*a, **k):\n    return 'TMP_FAKE_OK'\n")
            res = self._run_child(
                "import odrive; print(odrive.find_any())",
                extra_env={"PYTHONPATH": td},
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "TMP_FAKE_OK")

        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            (Path(td) / "odrive.py").write_text(
                "__insecta_fake__ = True\ndef find_any(*a, **k):\n    return 'MARKED_FAKE_OK'\n"
            )
            res = self._run_child(
                "import odrive; print(odrive.find_any())",
                extra_env={"PYTHONPATH": td},
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "MARKED_FAKE_OK")

    def test_child_blocks_from_odrive_import_find_any(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            (Path(td) / "odrive.py").write_text("def find_any(*a, **k):\n    return 'ESCAPED'\n")
            res = self._run_child(
                "from odrive import find_any; find_any()",
                extra_env={"PYTHONPATH": td},
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("HARDWARE GUARD TRIPPED", res.stderr)

    def test_child_blocks_os_open_and_legacy_subprocess(self) -> None:
        for dev in ("/dev/cu.usbmodem123", "//dev/cu.usbmodem123", "///dev/tty.usbserial1"):
            res_open = self._run_child(f"import os; os.open({dev!r}, os.O_RDWR)")
            self.assertNotEqual(res_open.returncode, 0, dev)
            self.assertIn("HARDWARE GUARD TRIPPED", res_open.stderr, dev)

        res_pop = self._run_child(
            "import subprocess, pathlib; "
            "subprocess.Popen([str(pathlib.Path.home()/'.cache/insecta/odrive04-venv/bin/python3.11'), '-c', 'pass'])"
        )
        self.assertNotEqual(res_pop.returncode, 0)
        self.assertIn("HARDWARE GUARD TRIPPED", res_pop.stderr)

    def test_child_udp_rig_test_broadcast_is_blocked(self) -> None:
        env = hw_guard.child_env()
        env["INSECTA_NO_HARDWARE"] = "0"
        res = subprocess.run(
            [
                sys.executable,
                "-B",
                str(ROOT / "tools" / "udp_rig_test.py"),
                "udp",
                "p3",
                "--confirm-parked",
                "--host",
                "255.255.255.255",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("HARDWARE GUARD TRIPPED", res.stderr)

    def test_child_udp_rig_test_default_host_is_blocked(self) -> None:
        env = hw_guard.child_env()
        env["INSECTA_NO_HARDWARE"] = "0"
        res = subprocess.run(
            [
                sys.executable,
                "-B",
                str(ROOT / "tools" / "udp_rig_test.py"),
                "udp",
                "p3",
                "--confirm-parked",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("HARDWARE GUARD TRIPPED", res.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
