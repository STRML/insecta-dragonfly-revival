#!/usr/bin/env python3
"""Read-only discovery probe for the Dragonfly Ethernet-to-UART bridge (confirmed transparent USR-TCP232-T2)."""

import argparse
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


def _bind_iface_darwin(sock: socket.socket, iface: str) -> None:
    if sys.platform == "darwin" and iface:
        idx = socket.if_nametoindex(iface)
        sock.setsockopt(socket.IPPROTO_IP, 25, struct.pack("I", idx))


def probe_broadcast(bind_ip: str, timeout: float, iface: str = "") -> list[tuple[str, tuple[str, int], bytes]]:
    responses: list[tuple[str, tuple[str, int], bytes]] = []
    sockets = []
    for label, port, payload in PROBES:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _bind_iface_darwin(sock, iface)
        sock.bind((bind_ip, 0))
        sock.setblocking(False)
        for dest in ("255.255.255.255", "169.254.255.255"):
            try:
                sock.sendto(payload, (dest, port))
            except OSError as exc:
                print(f"  [warn] {label} -> {dest}:{port}: {exc}")
        sockets.append((label, sock))

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        readable, _, _ = select.select([s for _, s in sockets], [], [], remaining)
        for r in readable:
            label = next(l for l, s in sockets if s is r)
            try:
                data, addr = r.recvfrom(2048)
                responses.append((label, addr, data))
            except OSError:
                pass

    for _, sock in sockets:
        sock.close()
    return responses


def probe_udp_c8(bind_ip: str, timeout: float, iface: str = "") -> list[tuple[tuple[str, int], bytes]]:
    """Send read-only Insecta 'c8\\r' serial query to UDP 20108 (never moves motors)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    _bind_iface_darwin(sock, iface)
    sock.bind((bind_ip, 0))
    sock.setblocking(False)
    for dest in ("255.255.255.255", "169.254.255.255"):
        try:
            sock.sendto(b"c8\r", (dest, 20108))
        except OSError as exc:
            print(f"  [warn] c8 -> {dest}:20108: {exc}")

    responses = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        readable, _, _ = select.select([sock], [], [], remaining)
        for r in readable:
            try:
                data, addr = r.recvfrom(2048)
                responses.append((addr, data))
            except OSError:
                pass
    sock.close()
    return responses


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bind-ip", default="0.0.0.0", help="Local IP of the rig Ethernet interface")
    ap.add_argument("--iface", default="", help="Optional interface name for ARP check (e.g. en6)")
    ap.add_argument("--timeout", type=float, default=1.5, help="Receive window in seconds")
    ap.add_argument("--send-c8", action="store_true", help="Also send read-only 'c8\\r' to UDP 20108")
    args = ap.parse_args()

    print(f"Probing Ethernet bridge on {args.iface} ({args.bind_ip})...")
    res = probe_broadcast(args.bind_ip, args.timeout, args.iface)
    if res:
        for label, addr, data in res:
            print(f"  [REPLY] {label} from {addr}: hex={data.hex()} ascii={data!r}")
    else:
        print("  No USR-IOT/HF UDP discovery replies received.")

    if args.send_c8:
        print("Sending read-only 'c8\\r' to UDP 20108...")
        c8_res = probe_udp_c8(args.bind_ip, args.timeout, args.iface)
        if c8_res:
            for addr, data in c8_res:
                print(f"  [c8 REPLY] from {addr}: {data!r}")
        else:
            print("  No reply to 'c8\\r' on UDP 20108.")

    if args.iface:
        arp = subprocess.run(["arp", "-a", "-i", args.iface], capture_output=True, text=True)
        print(f"ARP table on {args.iface}:")
        print(arp.stdout.strip() or "  (empty)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
