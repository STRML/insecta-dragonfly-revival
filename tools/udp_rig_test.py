#!/usr/bin/env python3
"""
Safe bench & rig tester for Insecta Dragonfly (Track A UDP/UART + Track B ODrive 0.5.6 ASCII).

Safety design:
  - Defaults to vdiv-safe tuning (`100 40 50 50 0 100` on Track A: `vel_limit=100` is slowest nominal due to firmware `0x0802068a vdiv.f32` bug, `travel=100` matches boot `P3` center; Track B clamped <= 34.0 turns).
  - Supports --dry-run to inspect exact wire packets without touching network/serial ports.
  - In UDP streaming mode, Ctrl-C automatically parks before exiting.
  - Park is always sent 3 times: after 150 ms without A frames the firmware swallows a single P2.

Examples:
  # Track A — Transparent USR-TCP232-T2 UDP bridge (port 20108, pin en6 on macOS!)
  python3 tools/udp_rig_test.py udp p3 --iface en6 --dry-run
  python3 tools/udp_rig_test.py udp p2 --iface en6
  # center / nudge stream absolute positions, so the rig must already be lifted to center with p3
  python3 tools/udp_rig_test.py udp center --at-center --iface en6 --duration 3.0 --travel 100
  python3 tools/udp_rig_test.py udp nudge --at-center --iface en6 --axis 5 --delta 1000 --duration 2.0

  # Track A — Direct ODrive USB CDC / UART ASCII (460800 baud)
  python3 tools/udp_rig_test.py serial-a --port /dev/cu.usbmodemXXXX c8
  python3 tools/udp_rig_test.py serial-a --port /dev/cu.usbmodemXXXX c80
  python3 tools/udp_rig_test.py serial-a --port /dev/cu.usbmodemXXXX move --axis 5 --u16 32767

  # Track B — Native ODrive 0.5.6 ASCII (115200 baud, hard-clamped 0..34 turns)
  python3 tools/udp_rig_test.py serial-b --port /dev/cu.usbmodemXXXX status
  python3 tools/udp_rig_test.py serial-b --port /dev/cu.usbmodemXXXX move --motor 0 --turns 2.0
"""

import argparse
import socket
import struct
import sys
import time

PARK_REPEATS = 3
KEEPALIVE_S = 0.05
TRACK_B_MAX_TURNS = 34.0  # 34 turns * 15 mm = 510 mm hard safety ceiling


def seconds(text: str) -> float:
    val = float(text)
    if not 0.0 < val <= 600.0:
        raise argparse.ArgumentTypeError("must be between 0 and 600 seconds")
    return val


def build_track_a_tuning(
    vel_lim: int = 100,
    accel_lim: int = 40,
    gain: int = 50,
    response: int = 50,
    rpm_gain: int = 0,
    travel: int = 100,
) -> bytes:
    """Native ODrive 0.4.8-dev G 0 command (transparent USR-TCP232-T2 bridge)."""
    return f"G 0 {int(vel_lim)} {int(accel_lim)} {int(gain)} {int(response)} {int(rpm_gain)} {int(travel)}\r".encode("ascii")


def build_track_a_frame(axes: list[int]) -> bytes:
    """Native ODrive 0.4.8-dev 6-axis UART4 batch forwarded raw by USR-TCP232-T2."""
    assert len(axes) == 6
    clamped = [max(0, min(65535, int(v))) for v in axes]
    return ("".join(f"A {i} {v}\r" for i, v in enumerate(clamped, start=1))).encode("ascii")


def send_udp(
    host: str,
    port: int,
    payload: bytes,
    dry_run: bool,
    bind_ip: str = "",
    iface: str = "",
) -> None:
    if dry_run:
        via = f" via {iface or bind_ip}" if (iface or bind_ip) else ""
        print(f"[DRY-RUN UDP -> {host}:{port}{via}] {payload!r}")
        return
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        if host.endswith(".255") or host == "255.255.255.255":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        if sys.platform == "darwin" and iface:
            # macOS routes 255.255.255.255 out en0 (Wi-Fi) unless IP_BOUND_IF (25) pins the NIC.
            idx = socket.if_nametoindex(iface)
            sock.setsockopt(socket.IPPROTO_IP, 25, struct.pack("I", idx))
        if bind_ip:
            sock.bind((bind_ip, 0))
        sock.sendto(payload, (host, port))
    finally:
        sock.close()


def send_udp_park(args: argparse.Namespace) -> None:
    for _ in range(PARK_REPEATS):
        send_udp(args.host, args.port, b"P2\r", args.dry_run, args.bind_ip, args.iface)
        time.sleep(0.03)


def cmd_udp(args: argparse.Namespace) -> int:
    vel = max(100, int(args.vel))  # Firmware 0x0802068a vdiv bug: < 100 runs FASTER!
    travel = max(20, min(100, int(args.travel)))
    g_pkt = build_track_a_tuning(
        vel_lim=vel,
        accel_lim=args.accel,
        gain=args.gain,
        response=args.response,
        rpm_gain=0,
        travel=travel,
    )
    if args.action == "p3":
        send_udp(args.host, args.port, g_pkt + b"P3\r", args.dry_run, args.bind_ip, args.iface)
        return 0
    if args.action == "p2":
        send_udp_park(args)
        return 0

    if not (args.at_center or args.dry_run):
        print("Error: center/nudge jump a parked rig to mid-height. Lift with p3, wait 10 s, then add --at-center.", file=sys.stderr)
        return 2
    frame = build_track_a_frame([32767] * 6)
    if args.action == "nudge":
        if not (1 <= args.axis <= 6):
            print("Error: --axis must be 1..6", file=sys.stderr)
            return 2
        if abs(args.delta) > 10000:
            print("Error: --delta capped at +/-10000 for safety (use FlyPT Mover for larger travel)", file=sys.stderr)
            return 2
        frame = f"A {args.axis} {32767 + args.delta}\r".encode("ascii")

    interval_s = max(0.005, args.interval_ms / 1000.0)  # Enforce >= 5 ms on Insecta 0.4.8-dev!
    if args.dry_run:
        print(f"[DRY-RUN INIT] {g_pkt!r} -> {frame!r} -> 20ms -> b'P0\\r'")
        print(f"[DRY-RUN STREAM {args.duration}s @ {interval_s*1000:.1f}ms] {frame!r}")
        return 0

    print(f"Streaming to {args.host}:{args.port} every {interval_s*1000:.1f} ms for {args.duration}s (Ctrl-C sends P2 park)...")
    end_t = time.monotonic() + args.duration
    try:
        # Send G 0 tuning, reset charge_pump with first A 1..6 batch, then wait 20 ms and send P0 to clear hold_zero.
        send_udp(args.host, args.port, g_pkt + frame, False, args.bind_ip, args.iface)
        time.sleep(0.02)
        send_udp(args.host, args.port, b"P0\r", False, args.bind_ip, args.iface)
        while time.monotonic() < end_t:
            send_udp(args.host, args.port, frame, False, args.bind_ip, args.iface)
            time.sleep(interval_s)
    except KeyboardInterrupt:
        print("\nInterrupted! Sending P2 (park)...")
        send_udp_park(args)
    return 0


def open_serial_or_dry(port: str, baud: int, lines: list[bytes], dry_run: bool,
                       keepalive: bytes = b"", duration: float = 0.0) -> int:
    if dry_run:
        for ln in lines:
            print(f"[DRY-RUN SERIAL {port} @ {baud}] {ln!r}")
        if keepalive:
            print(f"[DRY-RUN SERIAL {port} @ {baud}] {keepalive!r} every {KEEPALIVE_S * 1000:.0f} ms for {duration} s")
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
        end_t = time.monotonic() + duration
        while keepalive and time.monotonic() < end_t:
            ser.write(keepalive)
            ser.flush()
            time.sleep(KEEPALIVE_S)
    return 0


def cmd_serial_a(args: argparse.Namespace) -> int:
    keepalive = b""
    if args.action == "c8":
        lines = [b"c8\r"]
    elif args.action == "c80":
        lines = [b"C 8 0\r"]
    elif args.action == "c81":
        lines = [b"C 8 1\r"]
    elif args.action == "c70":
        lines = [b"C 7 0\r"]
    elif args.action == "c71":
        lines = [b"C 7 1\r"]
    elif args.action == "p3":
        lines = [build_track_a_tuning(), b"P 3\r"]
    elif args.action == "p2":
        lines = [b"P 2\r"] * PARK_REPEATS
    elif args.action == "move":
        # Note: firmware `x` (0x0802169c) passes vel_setpoint=0 and cannot move the shaft;
        # use native A <axis> <u16> + P 0 unlatch on a detached bench actuator instead.
        if not (1 <= args.axis <= 6):
            print("Error: --axis must be 1..6 (Board 1-2: 1..2, Board 3-4: 3..4, Board 5-6: 5..6)", file=sys.stderr)
            return 2
        if not (0 <= args.u16 <= 65535):
            print("Error: --u16 must be within 0..65535", file=sys.stderr)
            return 2
        # The shaft stops 150 ms after the last A frame, so keep sending it for --duration.
        keepalive = f"A {args.axis} {args.u16}\r".encode("ascii")
        lines = [build_track_a_tuning(), keepalive, b"P 0\r"]
    else:
        return 2
    return open_serial_or_dry(args.port, args.baud, lines, args.dry_run, keepalive, args.duration)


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
    p_udp.add_argument("--bind-ip", default="", help="Optional local source IP to bind")
    p_udp.add_argument("--iface", default="", help="Optional NIC name for macOS IP_BOUND_IF (e.g. en6)")
    p_udp.add_argument("--at-center", action="store_true", help="Confirm the rig is already lifted to center (required for center/nudge)")
    p_udp.add_argument("--axis", type=int, default=1, help="Axis 1..6 for nudge (only this axis is commanded)")
    p_udp.add_argument("--delta", type=int, default=1000, help="16-bit offset from 32767 for nudge")
    p_udp.add_argument("--duration", type=seconds, default=2.0)
    p_udp.add_argument("--interval-ms", type=float, default=5.0)
    p_udp.add_argument("--vel", type=int, default=100, help="Pinned >=100 (0x0802068a vdiv bug makes <100 FASTER)")
    p_udp.add_argument("--accel", type=int, default=40)
    p_udp.add_argument("--gain", type=int, default=50)
    p_udp.add_argument("--response", type=int, default=50)
    p_udp.add_argument("--travel", type=int, default=100, help="20..100 (100 matches boot P3 center)")
    p_udp.add_argument("--dry-run", action="store_true")

    p_sa = sub.add_parser("serial-a", help="Track A: Direct Insecta 0.4.8-dev ODrive serial (460800 baud)")
    p_sa.add_argument("action", choices=["c8", "c80", "c81", "c70", "c71", "p3", "p2", "move"])
    p_sa.add_argument("--port", required=True)
    p_sa.add_argument("--baud", type=int, default=460800)
    p_sa.add_argument("--axis", type=int, default=5, help="Global axis 1..6 for native A move")
    p_sa.add_argument("--u16", type=int, default=32767, help="16-bit setpoint 0..65535 for native A move")
    p_sa.add_argument("--duration", type=seconds, default=2.0, help="Seconds to keep a move's A frames alive")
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
