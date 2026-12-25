#!/usr/bin/env python3
"""Read-only discovery probe for the Dragonfly Ethernet-to-UART bridge (confirmed transparent USR-TCP232-T2)."""

import argparse
import math
import os
import select
import socket
import struct
import subprocess
import sys
import time

# Standard USR-IOT UDP discovery probes (safe read-only query frames)
PROBES = [
    ("USR-M0/T2/K2 search (UDP 1901)", 1901, bytes.fromhex("55aa5500258003a8")),
    ("USR-K/T2 alt search (UDP 1901)", 1901, bytes.fromhex("ff010102")),
    ("HF/USR AT discovery (UDP 48899)", 48899, b"HF-A11ASSISTHREAD"),
    ("USR-VCOM discovery (UDP 48899)", 48899, b"www.usr.cn"),
]
BROADCAST_DESTS = ("255.255.255.255", "169.254.255.255")


def _check_no_hw_dests(dests: tuple[str, ...]) -> None:
    if os.environ.get("INSECTA_NO_HARDWARE") != "1":
        return
    for dest in dests:
        if dest != "127.0.0.1":
            raise RuntimeError(f"Refusing non-127.0.0.1 UDP probe destination {dest!r} while INSECTA_NO_HARDWARE=1")


def _bind_iface_darwin(sock: socket.socket, iface: str) -> None:
    if sys.platform == "darwin" and iface:
        idx = socket.if_nametoindex(iface)
        sock.setsockopt(socket.IPPROTO_IP, 25, struct.pack("I", idx))


def _positive_timeout(text: str) -> float:
    val = float(text)
    if not (math.isfinite(val) and val > 0.0):
        raise argparse.ArgumentTypeError("timeout must be finite and > 0")
    return val


def probe_broadcast(bind_ip: str, timeout: float, iface: str = "") -> list[tuple[str, tuple[str, int], bytes]]:
    _check_no_hw_dests(BROADCAST_DESTS)
    responses: list[tuple[str, tuple[str, int], bytes]] = []
    sockets: list[tuple[str, socket.socket]] = []
    try:
        for label, port, payload in PROBES:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                _bind_iface_darwin(sock, iface)
                sock.bind((bind_ip, 0))
                sock.setblocking(False)
            except Exception:
                sock.close()
                raise
            sockets.append((label, sock))
            for dest in BROADCAST_DESTS:
                try:
                    sock.sendto(payload, (dest, port))
                except OSError as exc:
                    print(f"  [warn] {label} -> {dest}:{port}: {exc}")

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            readable, _, _ = select.select([s for _, s in sockets], [], [], remaining)
            for r in readable:
                label = next(l for l, s in sockets if s is r)
                try:
                    data, addr = r.recvfrom(2048)
                    responses.append((label, addr, data))
                except OSError:
                    pass
    finally:
        for _, sock in sockets:
            sock.close()
    return responses


def probe_udp_c8(bind_ip: str, timeout: float, iface: str = "") -> list[tuple[tuple[str, int], bytes]]:
    """Send read-only Insecta 'c8\\r' serial query to UDP 20108 (never moves motors)."""
    _check_no_hw_dests(BROADCAST_DESTS)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    responses: list[tuple[tuple[str, int], bytes]] = []
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _bind_iface_darwin(sock, iface)
        sock.bind((bind_ip, 0))
        sock.setblocking(False)
        for dest in BROADCAST_DESTS:
            try:
                sock.sendto(b"c8\r", (dest, 20108))
            except OSError as exc:
                print(f"  [warn] c8 -> {dest}:20108: {exc}")

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            readable, _, _ = select.select([sock], [], [], remaining)
            for r in readable:
                try:
                    data, addr = r.recvfrom(2048)
                    responses.append((addr, data))
                except OSError:
                    pass
    finally:
        sock.close()
    return responses


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bind-ip", default="0.0.0.0", help="Local IP of the rig Ethernet interface")
    ap.add_argument("--iface", default="", help="Optional interface name for ARP check and macOS IP_BOUND_IF (e.g. en6)")
    ap.add_argument("--timeout", type=_positive_timeout, default=1.5, help="Receive window in seconds")
    ap.add_argument("--send-c8", action="store_true", help="Also send read-only 'c8\\r' to UDP 20108")
    args = ap.parse_args()

    if sys.platform == "darwin" and not args.iface:
        print("  [warn] --iface omitted on macOS; broadcasts default to Wi-Fi (en0). Pass --iface en6 to pin rig Ethernet.", file=sys.stderr)

    target_desc = f"on {args.iface} ({args.bind_ip})" if args.iface else f"bound to {args.bind_ip}"
    print(f"Probing Ethernet bridge {target_desc}...")
    try:
        res = probe_broadcast(args.bind_ip, args.timeout, args.iface)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Error: failed to bind/probe interface {args.iface or args.bind_ip}: {exc}", file=sys.stderr)
        return 2

    if res:
        for label, addr, data in res:
            print(f"  [REPLY] {label} from {addr}: hex={data.hex()} ascii={data!r}")
    else:
        print("  No USR-IOT/HF UDP discovery replies received.")

    if args.send_c8:
        print("Sending read-only 'c8\\r' to UDP 20108...")
        try:
            c8_res = probe_udp_c8(args.bind_ip, args.timeout, args.iface)
        except RuntimeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"Error: failed to send c8 probe on {args.iface or args.bind_ip}: {exc}", file=sys.stderr)
            return 2
        if c8_res:
            for addr, data in c8_res:
                print(f"  [c8 REPLY] from {addr}: {data!r}")
        else:
            print("  No reply to 'c8\\r' on UDP 20108.")

    if args.iface:
        try:
            arp = subprocess.run(["arp", "-a", "-i", args.iface], capture_output=True, text=True)
        except OSError as exc:
            print(f"  [warn] arp table unavailable: {exc}", file=sys.stderr)
            return 0
        if arp.returncode != 0:
            print(f"  [warn] arp -a -i {args.iface} exited {arp.returncode}: {arp.stderr.strip()}", file=sys.stderr)
        else:
            print(f"ARP table on {args.iface}:")
            print(arp.stdout.strip() or "  (empty)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
