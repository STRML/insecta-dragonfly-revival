#!/usr/bin/env python3
"""
Safe bench & rig tester for Insecta Dragonfly (Track A UDP/UART + Track B ODrive 0.5.6 ASCII).

Safety design:
  - Defaults to vdiv-safe tuning (`100 40 50 50 0 100` on Track A: `vel_limit=100` is slowest nominal due to firmware `0x0802068a vdiv.f32` bug, `travel=100` matches boot `P3` center; Track B clamped <= 34.0 turns).
  - Supports --dry-run to inspect exact wire packets without touching network/serial ports.
  - In UDP streaming mode, Ctrl-C automatically sends P2\\r (park) before exiting.

Examples:
  # Track A — UDP bridge commands (port 20108)
  python3 tools/udp_rig_test.py udp p3 --dry-run
  python3 tools/udp_rig_test.py udp p2
  python3 tools/udp_rig_test.py udp center --duration 3.0 --travel 50
  python3 tools/udp_rig_test.py udp nudge --axis 5 --delta 1000 --duration 2.0

  # Track A — Direct ODrive USB CDC / UART ASCII (460800 baud)
  python3 tools/udp_rig_test.py serial-a --port /dev/cu.usbmodemXXXX c8
  python3 tools/udp_rig_test.py serial-a --port /dev/cu.usbmodemXXXX move --motor 0 --pos 5000 --speed 500

  # Track B — Native ODrive 0.5.6 ASCII (115200 baud, hard-clamped 0..34 turns)
  python3 tools/udp_rig_test.py serial-b --port /dev/cu.usbmodemXXXX status
  python3 tools/udp_rig_test.py serial-b --port /dev/cu.usbmodemXXXX move --motor 0 --turns 2.0
"""

import argparse
import socket
import sys
import time

TRACK_B_MAX_TURNS = 34.0  # 34 turns * 15 mm = 510 mm hard safety ceiling


def build_track_a_frame(
    axes: list[int],
    rpm: int = 0,
    accel_pedal: int = 0,
    vel_lim: int = 100,
    accel_lim: int = 40,
    gain: int = 50,
    response: int = 50,
    rpm_gain: int = 0,
    travel: int = 100,
) -> bytes:
    assert len(axes) == 6
    clamped = [max(0, min(65535, int(v))) for v in axes]
    line = (
        f"A {clamped[0]} {clamped[1]} {clamped[2]} {clamped[3]} {clamped[4]} {clamped[5]} "
        f"{rpm} {accel_pedal} {vel_lim} {accel_lim} {gain} {response} {rpm_gain} {travel}\r"
    )
    return line.encode("ascii")


def send_udp(host: str, port: int, payload: bytes, dry_run: bool) -> None:
    if dry_run:
        print(f"[DRY-RUN UDP -> {host}:{port}] {payload!r}")
        return
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        if host.endswith(".255") or host == "255.255.255.255":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(payload, (host, port))
    finally:
        sock.close()


def cmd_udp(args: argparse.Namespace) -> int:
    if args.action == "p3":
        send_udp(args.host, args.port, b"P3\r", args.dry_run)
        return 0
    if args.action == "p2":
        send_udp(args.host, args.port, b"P2\r", args.dry_run)
        return 0

    axes = [32767] * 6
    if args.action == "nudge":
        if not (1 <= args.axis <= 6):
            print("Error: --axis must be 1..6", file=sys.stderr)
            return 2
        if abs(args.delta) > 10000:
            print("Error: --delta capped at +/-10000 for safety (use FlyPT Mover for larger travel)", file=sys.stderr)
            return 2
        axes[args.axis - 1] = 32767 + args.delta

    frame = build_track_a_frame(
        axes=axes,
        vel_lim=args.vel,
        accel_lim=args.accel,
        gain=args.gain,
        response=args.response,
        rpm_gain=0,
        travel=args.travel,
    )

    interval_s = max(0.005, args.interval_ms / 1000.0)  # Enforce >= 5 ms on Insecta 0.4.8-dev!
    if args.dry_run:
        print(f"[DRY-RUN STREAM {args.duration}s @ {interval_s*1000:.1f}ms] {frame!r}")
        return 0

    print(f"Streaming to {args.host}:{args.port} every {interval_s*1000:.1f} ms for {args.duration}s (Ctrl-C sends P2 park)...")
    end_t = time.monotonic() + args.duration
    try:
        while time.monotonic() < end_t:
            send_udp(args.host, args.port, frame, dry_run=False)
            time.sleep(interval_s)
    except KeyboardInterrupt:
        print("\nInterrupted! Sending P2 (park)...")
        send_udp(args.host, args.port, b"P2\r", dry_run=False)
    return 0


def open_serial_or_dry(port: str, baud: int, lines: list[bytes], dry_run: bool) -> int:
    if dry_run:
        for ln in lines:
            print(f"[DRY-RUN SERIAL {port} @ {baud}] {ln!r}")
        return 0
    try:
        import serial  # type: ignore
    except ImportError:
        print("Error: pyserial not installed. Run inside your odrivetool venv or `pip install pyserial`.", file=sys.stderr)
        return 2
    with serial.Serial(port, baud, timeout=1.0) as ser:
        for ln in lines:
            ser.write(ln)
            ser.flush()
            time.sleep(0.05)
            resp = ser.read_all()
            print(f"TX: {ln!r}  |  RX: {resp!r}")
    return 0


def cmd_serial_a(args: argparse.Namespace) -> int:
    if args.action == "c8":
        lines = [b"c8\n"]
    elif args.action == "p3":
        lines = [b"P 3\n"]
    elif args.action == "p2":
        lines = [b"P 2\n"]
    elif args.action == "move":
        if args.motor not in (0, 1):
            print("Error: --motor must be 0 or 1", file=sys.stderr)
            return 2
        if not (0.0 <= args.pos <= 140000.0):
            print("Error: --pos must be within 0..140000 counts", file=sys.stderr)
            return 2
        lines = [f"x {args.motor} {args.pos:.1f} {args.speed:.1f}\n".encode("ascii")]
    else:
        return 2
    return open_serial_or_dry(args.port, args.baud, lines, args.dry_run)


def cmd_serial_b(args: argparse.Namespace) -> int:
    if args.action == "status":
        lines = [
            b"r vbus_voltage\n",
            b"r axis0.current_state\n",
            b"r axis0.error\n",
            b"r axis0.encoder.pos_estimate\n",
            b"r axis1.current_state\n",
            b"r axis1.error\n",
            b"r axis1.encoder.pos_estimate\n",
        ]
    elif args.action == "move":
        if args.motor not in (0, 1):
            print("Error: --motor must be 0 or 1", file=sys.stderr)
            return 2
        if not (0.0 <= args.turns <= TRACK_B_MAX_TURNS):
            print(f"Error: --turns must be within 0.0..{TRACK_B_MAX_TURNS} turns!", file=sys.stderr)
            return 2
        lines = [f"p {args.motor} {args.turns:.3f}\n".encode("ascii")]
    else:
        return 2
    return open_serial_or_dry(args.port, args.baud, lines, args.dry_run)


def main() -> int:
    ap = argparse.ArgumentParser(description="Safe bench tester for Insecta Dragonfly (Track A & Track B)")
    sub = ap.add_subparsers(dest="mode", required=True)

    p_udp = sub.add_parser("udp", help="Track A: Send UDP commands to PSU housing bridge (port 20108)")
    p_udp.add_argument("action", choices=["p3", "p2", "center", "nudge"])
    p_udp.add_argument("--host", default="255.255.255.255")
    p_udp.add_argument("--port", type=int, default=20108)
    p_udp.add_argument("--axis", type=int, default=1, help="Axis 1..6 for nudge")
    p_udp.add_argument("--delta", type=int, default=1000, help="16-bit offset from 32767 for nudge")
    p_udp.add_argument("--duration", type=float, default=2.0)
    p_udp.add_argument("--interval-ms", type=float, default=5.0)
    p_udp.add_argument("--vel", type=int, default=100, help="Keep at 100 (0x0802068a vdiv bug makes <100 FASTER)")
    p_udp.add_argument("--accel", type=int, default=40)
    p_udp.add_argument("--gain", type=int, default=50)
    p_udp.add_argument("--response", type=int, default=50)
    p_udp.add_argument("--travel", type=int, default=100, help="20..100 (100 matches boot P3 center)")
    p_udp.add_argument("--dry-run", action="store_true")

    p_sa = sub.add_parser("serial-a", help="Track A: Direct Insecta 0.4.8-dev ODrive serial (460800 baud)")
    p_sa.add_argument("action", choices=["c8", "p3", "p2", "move"])
    p_sa.add_argument("--port", required=True)
    p_sa.add_argument("--baud", type=int, default=460800)
    p_sa.add_argument("--motor", type=int, default=0)
    p_sa.add_argument("--pos", type=float, default=5000.0)
    p_sa.add_argument("--speed", type=float, default=500.0)
    p_sa.add_argument("--dry-run", action="store_true")

    p_sb = sub.add_parser("serial-b", help="Track B: Native ODrive 0.5.6 ASCII serial (115200 baud)")
    p_sb.add_argument("action", choices=["status", "move"])
    p_sb.add_argument("--port", required=True)
    p_sb.add_argument("--baud", type=int, default=115200)
    p_sb.add_argument("--motor", type=int, default=0)
    p_sb.add_argument("--turns", type=float, default=2.0)
    p_sb.add_argument("--dry-run", action="store_true")

    args = ap.parse_args()
    if args.mode == "udp":
        return cmd_udp(args)
    if args.mode == "serial-a":
        return cmd_serial_a(args)
    return cmd_serial_b(args)


if __name__ == "__main__":
    raise SystemExit(main())
