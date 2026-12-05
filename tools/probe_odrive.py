#!/usr/bin/env python3
"""Read-only diagnostic probe for a USB-connected ODrive board.

Note on Python/Fibre compatibility:
  - System `odrive` (0.6.x) only talks to ODrive 0.5.x firmware.
  - For Track A (Insecta 0.4.8-dev, legacy Fibre v0.1), run with the durable legacy venv:
    DYLD_LIBRARY_PATH=/opt/homebrew/lib ~/.cache/insecta/odrive04-venv/bin/python3.11 tools/probe_odrive.py
"""

import sys
import odrive


def safe_get(obj, attr, default="<n/a>"):
    try:
        cur = obj
        for part in attr.split("."):
            cur = getattr(cur, part)
        return cur
    except Exception:
        return default


def main() -> int:
    print("Searching for ODrive over USB (timeout 60s; Fibre v0.1 schema read takes ~20-25s)...")
    odrv = odrive.find_any(timeout=60)
    if odrv is None:
        print("No ODrive found over USB.")
        return 1

    sn = safe_get(odrv, "serial_number", 0)
    sn_hex = f"0x{sn:016x}" if isinstance(sn, int) else str(sn)
    print(f"Connected!")
    print(f"  serial_number : {sn} ({sn_hex})")
    print(
        f"  hw_version    : v{safe_get(odrv, 'hw_version_major')}.{safe_get(odrv, 'hw_version_minor')}-{safe_get(odrv, 'hw_version_variant')}V"
    )
    print(
        f"  fw_version    : {safe_get(odrv, 'fw_version_major')}.{safe_get(odrv, 'fw_version_minor')}.{safe_get(odrv, 'fw_version_revision')} (unreleased={safe_get(odrv, 'fw_version_unreleased')})"
    )
    print(f"  vbus_voltage  : {safe_get(odrv, 'vbus_voltage'):.3f} V")
    print(f"  brake_res     : {safe_get(odrv, 'config.brake_resistance')} Ohm")
    print(f"  ov_trip_level : {safe_get(odrv, 'config.dc_bus_overvoltage_trip_level')} V")
    print(f"  user_cfg_load : {safe_get(odrv, 'user_config_loaded')}")

    for ax_name in ("axis0", "axis1"):
        ax = getattr(odrv, ax_name)
        print(f"  [{ax_name}]")
        print(f"    state       : {safe_get(ax, 'current_state')} | axis.error={hex(safe_get(ax, 'error', 0)) if isinstance(safe_get(ax, 'error', 0), int) else safe_get(ax, 'error')}")
        print(f"    motor       : calibrated={safe_get(ax, 'motor.is_calibrated')}, pre_cal={safe_get(ax, 'motor.config.pre_calibrated')}, error={hex(safe_get(ax, 'motor.error', 0)) if isinstance(safe_get(ax, 'motor.error', 0), int) else safe_get(ax, 'motor.error')}, pole_pairs={safe_get(ax, 'motor.config.pole_pairs')}, R={safe_get(ax, 'motor.config.phase_resistance')}, L={safe_get(ax, 'motor.config.phase_inductance')}")
        print(f"    encoder     : ready={safe_get(ax, 'encoder.is_ready')}, pre_cal={safe_get(ax, 'encoder.config.pre_calibrated')}, error={hex(safe_get(ax, 'encoder.error', 0)) if isinstance(safe_get(ax, 'encoder.error', 0), int) else safe_get(ax, 'encoder.error')}, cpr={safe_get(ax, 'encoder.config.cpr')}, pos={safe_get(ax, 'encoder.pos_estimate')}, offset={safe_get(ax, 'encoder.config.offset', safe_get(ax, 'encoder.config.phase_offset'))}")
        print(f"    controller  : drive_id={safe_get(ax, 'controller.config.drive_id')}, trav_upper={safe_get(ax, 'controller.config.trav_upper_lim')}, vel_lim={safe_get(ax, 'controller.config.vel_limit')}, control_mode={safe_get(ax, 'controller.config.control_mode')}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
