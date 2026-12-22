#!/usr/bin/env python3
"""Configure and verify a Track A (Insecta 0.4.8-dev) ODrive board over USB (legacy odrive 0.4.12).

Run on macOS with the durable legacy Fibre v0.1 venv:
  DYLD_LIBRARY_PATH=/opt/homebrew/lib ~/.cache/insecta/odrive04-venv/bin/python3.11 tools/track_a_configure.py --board 56
"""

import argparse
import json
import struct
import time
from pathlib import Path

import odrive


EXPECTED_SERIALS = {
    "12": 0x0000205135853056,
    "34": 0x0000207C35853056,
    "56": 0x0000207835843056,
}


EXPECTED_DRIVE_IDS = {"12": 120, "34": 121, "56": 122}

IDLE_BOOT = {
    "startup_motor_calibration": False,
    "startup_encoder_offset_calibration": False,
    "startup_encoder_index_search": False,
    "startup_closed_loop_control": False,
    "startup_sensorless_control": False,
}
CLOSED_LOOP_BOOT = {**IDLE_BOOT, "startup_encoder_index_search": True, "startup_closed_loop_control": True}


MISSING = object()


def float32(val: float) -> float:
    return struct.unpack("<f", struct.pack("<f", val))[0]


def same_value(want, got) -> bool:
    if type(got) is float and type(want) in (int, float):
        return float32(want) == float32(got)  # The board stores float32
    return want == got and isinstance(want, bool) == isinstance(got, bool)


def find_mismatches(obj, data: dict, prefix: str = "") -> list[str]:
    """Fields whose value on the board differs from data."""
    out: list[str] = []
    for k, want in data.items():
        path = f"{prefix}.{k}" if prefix else k
        got = getattr(obj, k, MISSING)
        if got is MISSING:
            out.append(f"{path}: not on the board")
        elif isinstance(want, dict):
            out += find_mismatches(got, want, path)
        elif not same_value(want, got):
            out.append(f"{path}: want {want!r}, board has {got!r}")
    return out


def report_mismatches(odrv, wanted: dict) -> bool:
    bad = find_mismatches(odrv, wanted)
    for line in bad:
        print("  [mismatch]", line)
    return bool(bad)


def set_nested(obj, data: dict, prefix: str = "") -> tuple[int, list[str]]:
    written = 0
    skipped: list[str] = []
    for k, v in data.items():
        path = f"{prefix}.{k}" if prefix else k
        if not hasattr(obj, k):
            skipped.append(f"{path} (missing attr)")
            continue
        if isinstance(v, dict):
            w, s = set_nested(getattr(obj, k), v, path)
            written += w
            skipped.extend(s)
        else:
            try:
                setattr(obj, k, v)
                written += 1
            except Exception as exc:
                skipped.append(f"{path}={v!r} ({exc})")
    return written, skipped


def print_summary(odrv) -> None:
    sn = odrv.serial_number
    print(f"Board serial  : {sn} (0x{sn:016x})")
    print(f"  hw / fw     : v{odrv.hw_version_major}.{odrv.hw_version_minor}-{odrv.hw_version_variant}V / {odrv.fw_version_major}.{odrv.fw_version_minor}.{odrv.fw_version_revision} (unrel={odrv.fw_version_unreleased})")
    print(f"  vbus        : {odrv.vbus_voltage:.3f} V | brake_res={odrv.config.brake_resistance:.2f} | ov_trip={odrv.config.dc_bus_overvoltage_trip_level:.2f} V")
    print(f"  user_cfg    : {odrv.user_config_loaded}")
    for ax_name in ("axis0", "axis1"):
        ax = getattr(odrv, ax_name)
        print(f"  [{ax_name}] state={ax.current_state} err={hex(ax.error)} m_err={hex(ax.motor.error)} e_err={hex(ax.encoder.error)}")
        print(f"    startup   : idx={ax.config.startup_encoder_index_search} cl={ax.config.startup_closed_loop_control} mcal={ax.config.startup_motor_calibration} ecal={ax.config.startup_encoder_offset_calibration}")
        print(f"    motor     : cal={ax.motor.is_calibrated} pre_cal={ax.motor.config.pre_calibrated} pp={ax.motor.config.pole_pairs} R={ax.motor.config.phase_resistance:.5f} L={ax.motor.config.phase_inductance*1e6:.2f}uH Ilim={ax.motor.config.current_lim}")
        print(f"    encoder   : ready={ax.encoder.is_ready} pre_cal={ax.encoder.config.pre_calibrated} cpr={ax.encoder.config.cpr} off={ax.encoder.config.offset} pos={ax.encoder.pos_estimate:.1f}")
        print(f"    ctrl      : drive_id={ax.controller.config.drive_id} trav_upper={ax.controller.config.trav_upper_lim} vel_lim={ax.controller.config.vel_limit:.1f} Ipeak={ax.controller.config.current_peak}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board", choices=["12", "34", "56"], required=True)
    ap.add_argument("--config", type=Path, help="JSON config file to restore")
    boot = ap.add_mutually_exclusive_group()
    boot.add_argument("--safe-idle-boot", action="store_true", help="Force all startup_* flags False (zero motion on reboot)")
    boot.add_argument("--enable-startup", action="store_true", help="Enable startup_encoder_index_search + startup_closed_loop_control (add --save to keep it)")
    ap.add_argument("--test-index", choices=["axis0", "axis1", "both"], help="Run index search + closed-loop check on specified axis")
    ap.add_argument("--save", action="store_true", help="Call save_configuration() and wait for reboot")
    ap.add_argument("--timeout", type=float, default=30.0)
    args = ap.parse_args()

    wanted: dict = {}
    if args.config:
        wanted = json.loads(args.config.read_text())
        want_id = EXPECTED_DRIVE_IDS[args.board]
        ids = [wanted[ax]["controller"]["config"]["drive_id"] for ax in ("axis0", "axis1")]
        if ids != [want_id, want_id]:
            print(f"ERROR: {args.config} has drive_id {ids}, but Board {args.board} needs {want_id} on both axes!")
            return 2
    if args.safe_idle_boot or args.enable_startup:
        for ax_name in ("axis0", "axis1"):
            flags = IDLE_BOOT if args.safe_idle_boot else CLOSED_LOOP_BOOT
            wanted.setdefault(ax_name, {}).setdefault("config", {}).update(flags)

    print(f"Connecting to ODrive 0.4.8 over USB (timeout {args.timeout}s)...")
    odrv = odrive.find_any(timeout=args.timeout)
    expected = EXPECTED_SERIALS[args.board]
    if odrv.serial_number != expected:
        print(f"ERROR: Connected serial 0x{odrv.serial_number:016x} != expected Board {args.board} (0x{expected:016x})!")
        return 2

    print("--- BEFORE ---")
    print_summary(odrv)

    if wanted:
        # Ensure both axes are IDLE before writing config
        odrv.axis0.requested_state = 1
        odrv.axis1.requested_state = 1
        time.sleep(0.1)
        written, skipped = set_nested(odrv, wanted)
        print(f"Wrote {written} config fields ({len(skipped)} skipped).")
        for s in skipped:
            print("  [skip]", s)
        if report_mismatches(odrv, wanted) or skipped:
            print("ERROR: the board does not hold the requested config. Nothing was saved to flash.")
            return 1

    if args.test_index:
        axes = ["axis0", "axis1"] if args.test_index == "both" else [args.test_index]
        for ax_name in axes:
            ax = getattr(odrv, ax_name)
            ax.error = 0
            ax.motor.error = 0
            ax.encoder.error = 0
            print(f"Testing {ax_name}: requesting ENCODER_INDEX_SEARCH (state 6)...")
            ax.requested_state = 6
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                time.sleep(0.25)
                if ax.current_state == 1:
                    break
            print(f"  after index search: state={ax.current_state} err={hex(ax.error)} m_err={hex(ax.motor.error)} e_err={hex(ax.encoder.error)} ready={ax.encoder.is_ready} pos={ax.encoder.pos_estimate:.1f}")
            if ax.error == 0 and ax.encoder.is_ready:
                print(f"  {ax_name} index FOUND! Briefly verifying CLOSED_LOOP_CONTROL (state 8)...")
                ax.requested_state = 8
                time.sleep(0.6)
                print(f"  in closed loop: state={ax.current_state} err={hex(ax.error)} m_err={hex(ax.motor.error)} pos={ax.encoder.pos_estimate:.1f}")
                ax.requested_state = 1
                time.sleep(0.2)

    if args.save:
        # Always save in IDLE with errors cleared
        odrv.axis0.requested_state = 1
        odrv.axis1.requested_state = 1
        odrv.axis0.error = 0
        odrv.axis1.error = 0
        odrv.axis0.motor.error = 0
        odrv.axis1.motor.error = 0
        odrv.axis0.encoder.error = 0
        odrv.axis1.encoder.error = 0
        time.sleep(0.1)
        print("--- IN RAM (BEFORE SAVE) ---")
        print_summary(odrv)
        print("Calling save_configuration()...")
        try:
            odrv.save_configuration()
            print("  save_configuration() returned cleanly.")
        except Exception as exc:
            print(f"  save_configuration() raised {type(exc).__name__}: {exc!r}")
            print("ERROR: config not confirmed in flash. Skipped the reboot, which would boot the old startup flags.")
            return 1
        time.sleep(2.5)
        uptime_before = odrv.system_stats.uptime
        print("Calling reboot()...")
        try:
            odrv.reboot()
        except Exception as exc:
            print(f"  reboot() disconnect (expected): {type(exc).__name__}: {exc!r}")
        time.sleep(3.5)
        print("Reconnecting after reboot to verify persisted NVM...")
        odrv = odrive.find_any(serial_number=f"{expected:012X}", timeout=args.timeout)
        print("--- AFTER REBOOT ---")
        print_summary(odrv)
        if odrv.system_stats.uptime >= uptime_before:
            print("ERROR: the board never rebooted, so flash is unverified. Power-cycle it and check again.")
            return 1
        if not odrv.user_config_loaded:
            print("ERROR: the board booted with factory defaults: no saved config was found in flash.")
            return 1
        if report_mismatches(odrv, wanted):
            print("ERROR: flash does not hold the requested config after reboot.")
            return 1
    else:
        print("--- AFTER ---")
        print_summary(odrv)
        if wanted:
            print("NOT SAVED: these settings are in RAM only and are lost at power-off. Add --save to keep them.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
