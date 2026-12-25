#!/usr/bin/env python3
"""Read-only diagnostic probe for a USB-connected ODrive board.

Note on Python/Fibre compatibility:
  - System `odrive` (0.6.x) only talks to ODrive 0.5.x firmware.
  - For Track A (Insecta 0.4.8-dev, legacy Fibre v0.1), run with the durable legacy venv:
    DYLD_LIBRARY_PATH=/opt/homebrew/lib ~/.cache/insecta/odrive04-venv/bin/python3.11 tools/probe_odrive.py
"""

import argparse
import math
import os
import sys
import tempfile
from pathlib import Path

MISSING = object()


def _is_fake_odrive(mod) -> bool:
    if getattr(mod, "__insecta_fake__", False):
        return True
    mod_file = getattr(mod, "__file__", None)
    if not mod_file:
        return False
    mod_path = Path(mod_file).resolve()
    tmp_roots = {Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()}
    return any(mod_path.is_relative_to(root) for root in tmp_roots)


def _load_odrive():
    try:
        import odrive  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "odrive package not installed. Run inside ~/.cache/insecta/odrive04-venv/bin/python3.11."
        ) from exc
    if os.environ.get("INSECTA_NO_HARDWARE") == "1" and not _is_fake_odrive(odrive):
        raise RuntimeError("Refusing real odrive.find_any() while INSECTA_NO_HARDWARE=1")
    return odrive


def safe_get(obj, attr, default="<n/a>"):
    try:
        cur = obj
        for part in attr.split("."):
            cur = getattr(cur, part)
        return cur
    except Exception:
        return default


def _fmt_hex_or_raw(val) -> str:
    return hex(val) if isinstance(val, int) and not isinstance(val, bool) else str(val)


def _positive_seconds(text: str) -> float:
    val = float(text)
    if not (math.isfinite(val) and val > 0.0):
        raise argparse.ArgumentTypeError("timeout must be finite and > 0")
    return val


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--timeout", type=_positive_seconds, default=60.0, help="USB discovery timeout in seconds")
    args = ap.parse_args()

    try:
        odrive = _load_odrive()
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    print(f"Searching for ODrive over USB (timeout {args.timeout:g}s; Fibre v0.1 schema read takes ~20-25s)...")
    odrv = odrive.find_any(timeout=args.timeout)
    if odrv is None:
        print("No ODrive found over USB.")
        return 1

    sn = safe_get(odrv, "serial_number", 0)
    sn_hex = f"0x{sn:016x}" if isinstance(sn, int) and not isinstance(sn, bool) else str(sn)
    vbus = safe_get(odrv, "vbus_voltage")
    vbus_str = f"{vbus:.3f} V" if isinstance(vbus, (int, float)) and not isinstance(vbus, bool) else str(vbus)
    print("Connected!")
    print(f"  serial_number : {sn} ({sn_hex})")
    print(
        f"  hw_version    : v{safe_get(odrv, 'hw_version_major')}.{safe_get(odrv, 'hw_version_minor')}-{safe_get(odrv, 'hw_version_variant')}V"
    )
    print(
        f"  fw_version    : {safe_get(odrv, 'fw_version_major')}.{safe_get(odrv, 'fw_version_minor')}.{safe_get(odrv, 'fw_version_revision')} (unreleased={safe_get(odrv, 'fw_version_unreleased')})"
    )
    print(f"  vbus_voltage  : {vbus_str}")
    print(f"  brake_res     : {safe_get(odrv, 'config.brake_resistance')} Ohm")
    print(f"  ov_trip_level : {safe_get(odrv, 'config.dc_bus_overvoltage_trip_level')} V")
    print(f"  user_cfg_load : {safe_get(odrv, 'user_config_loaded')}")

    for ax_name in ("axis0", "axis1"):
        ax = getattr(odrv, ax_name, None)
        if ax is None:
            print(f"  [{ax_name}] <n/a>")
            continue
        enc_offset = safe_get(ax, "encoder.config.offset", MISSING)
        if enc_offset is MISSING:
            enc_offset = safe_get(ax, "encoder.config.phase_offset")
        print(f"  [{ax_name}]")
        print(f"    state       : {safe_get(ax, 'current_state')} | axis.error={_fmt_hex_or_raw(safe_get(ax, 'error', 0))}")
        print(f"    motor       : calibrated={safe_get(ax, 'motor.is_calibrated')}, pre_cal={safe_get(ax, 'motor.config.pre_calibrated')}, error={_fmt_hex_or_raw(safe_get(ax, 'motor.error', 0))}, pole_pairs={safe_get(ax, 'motor.config.pole_pairs')}, R={safe_get(ax, 'motor.config.phase_resistance')}, L={safe_get(ax, 'motor.config.phase_inductance')}")
        print(f"    encoder     : ready={safe_get(ax, 'encoder.is_ready')}, pre_cal={safe_get(ax, 'encoder.config.pre_calibrated')}, error={_fmt_hex_or_raw(safe_get(ax, 'encoder.error', 0))}, cpr={safe_get(ax, 'encoder.config.cpr')}, pos={safe_get(ax, 'encoder.pos_estimate')}, offset={enc_offset}")
        print(f"    controller  : drive_id={safe_get(ax, 'controller.config.drive_id')}, trav_upper={safe_get(ax, 'controller.config.trav_upper_lim')}, vel_lim={safe_get(ax, 'controller.config.vel_limit')}, control_mode={safe_get(ax, 'controller.config.control_mode')}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
