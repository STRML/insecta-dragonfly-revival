#!/usr/bin/env python3
"""Configure and verify a Track A (Insecta 0.4.8-dev) ODrive board over USB (legacy odrive 0.4.12).

Run on macOS with the durable legacy Fibre v0.1 venv:
  DYLD_LIBRARY_PATH=/opt/homebrew/lib ~/.cache/insecta/odrive04-venv/bin/python3.11 tools/track_a_configure.py --board 56
"""

import argparse
import json
import math
import os
import struct
import tempfile
import time
from pathlib import Path

EXPECTED_SERIALS = {
    "12": 0x0000205135853056,
    "34": 0x0000207C35853056,
    "56": 0x0000207835843056,
}

EXPECTED_DRIVE_IDS = {"12": 120, "34": 121, "56": 122}

# Verified (encoder.offset, motor.direction) signatures for each physical board
KNOWN_BOARD_CALIBRATION = {
    "12": {"axis0": (-1539, -1), "axis1": (-3674, -1)},
    "34": {"axis0": (3733, 1), "axis1": (-4014, -1)},
    "56": {"axis0": (4077, 1), "axis1": (-3638, -1)},
}

IDLE_BOOT = {
    "startup_motor_calibration": False,
    "startup_encoder_offset_calibration": False,
    "startup_encoder_index_search": False,
    "startup_closed_loop_control": False,
    "startup_sensorless_control": False,
}
CLOSED_LOOP_BOOT = {**IDLE_BOOT, "startup_encoder_index_search": True, "startup_closed_loop_control": True}

DEAD_TIMER_TOLERATED_LEAF_KEYS = frozenset({"deadstop_calibrate", "control_mode"})
CALIBRATION_FIELDS = (
    ("motor", "config", "pre_calibrated"),
    ("motor", "config", "phase_resistance"),
    ("motor", "config", "phase_inductance"),
    ("motor", "config", "direction"),
    ("encoder", "config", "pre_calibrated"),
    ("encoder", "config", "offset"),
    ("encoder", "config", "offset_float"),
)

FLOAT32_MAX = 3.4028234663852886e38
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


def strip_meta(data: dict) -> dict:
    """Drop _* metadata keys (such as _insecta_meta) recursively before applying to an ODrive."""
    out: dict = {}
    for k, v in data.items():
        if isinstance(k, str) and k.startswith("_"):
            continue
        out[k] = strip_meta(v) if isinstance(v, dict) else v
    return out


def _find_non_config_leaf(data: dict, parts: tuple[str, ...] = ()) -> str | None:
    """Return the first leaf path that does not live under a .config subtree, or None if all are config leaves."""
    for k, v in data.items():
        cur = (*parts, str(k))
        if isinstance(v, dict):
            bad = _find_non_config_leaf(v, cur)
            if bad is not None:
                return bad
        elif "config" not in cur[:-1]:
            return ".".join(cur)
    return None


def _get_nested(data: dict, keys: tuple[str, ...]):
    cur = data
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return MISSING
        cur = cur[k]
    return cur


def _is_finite_number(val) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def float32(val: float) -> float:
    return struct.unpack("<f", struct.pack("<f", val))[0]


def parse_number(text: str) -> int | float:
    """Python's json accepts Infinity, NaN and 1e999. An infinite vel_limit must never reach flash."""
    val = float(text)
    if not abs(val) <= FLOAT32_MAX:
        raise ValueError(f"{text} is not a finite float32")
    return int(text) if text.lstrip("-").isdigit() else val


def same_value(want, got) -> bool:
    if type(got) is float and type(want) in (int, float):
        return float32(want) == float32(got)  # The board stores float32
    return want == got and isinstance(want, bool) == isinstance(got, bool)


def find_mismatches(obj, data: dict, prefix: str = "", tolerate_dead_timer: bool = False) -> list[str]:
    """Fields whose value on the board differs from data."""
    out: list[str] = []
    for k, want in data.items():
        if isinstance(k, str) and k.startswith("_"):
            continue
        path = f"{prefix}.{k}" if prefix else k
        got = getattr(obj, k, MISSING)
        if got is MISSING:
            out.append(f"{path}: not on the board")
        elif isinstance(want, dict):
            out += find_mismatches(got, want, path, tolerate_dead_timer=tolerate_dead_timer)
        elif not same_value(want, got):
            if tolerate_dead_timer and k in DEAD_TIMER_TOLERATED_LEAF_KEYS and ".controller.config." in path:
                print(f"  [warn] post-boot dead_timer shift tolerated on {path}: want {want!r}, board has {got!r}")
                continue
            out.append(f"{path}: want {want!r}, board has {got!r}")
    return out


def report_mismatches(odrv, wanted: dict, tolerate_dead_timer: bool = False) -> bool:
    bad = find_mismatches(odrv, wanted, tolerate_dead_timer=tolerate_dead_timer)
    for line in bad:
        print("  [mismatch]", line)
    return bool(bad)


def set_nested(obj, data: dict, prefix: str = "") -> tuple[int, list[str]]:
    written = 0
    skipped: list[str] = []
    for k, v in data.items():
        if isinstance(k, str) and k.startswith("_"):
            continue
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


def validate_config(raw: dict, board: str, path: Path) -> tuple[dict | None, str | None]:
    """Validate metadata, board identity, and non-overridable hardware safety invariants."""
    if not isinstance(raw, dict):
        return None, f"ERROR: {path} root must be a JSON object."

    meta = raw.get("_insecta_meta")
    if meta is not None:
        if not isinstance(meta, dict):
            return None, f"ERROR: {path} has malformed _insecta_meta (expected object)."
        schema_ver = meta.get("schema_version")
        if schema_ver is not None and schema_ver != 1:
            return None, f"ERROR: {path} has unsupported _insecta_meta.schema_version={schema_ver!r}."
        meta_board = meta.get("board")
        if meta_board != board:
            return None, f"ERROR: {path} _insecta_meta.board={meta_board!r}, expected {board!r}!"

    clean = strip_meta(raw)
    bad_leaf = _find_non_config_leaf(clean)
    if bad_leaf is not None:
        return None, f"ERROR: {path} writes non-config runtime attribute {bad_leaf!r}; only .config subtrees are allowed."
    want_id = EXPECTED_DRIVE_IDS[board]
    ids = []
    for ax_name in ("axis0", "axis1"):
        ax_cfg = clean.get(ax_name)
        if not isinstance(ax_cfg, dict):
            return None, f"ERROR: {path} is missing object {ax_name!r}."
        did = _get_nested(ax_cfg, ("controller", "config", "drive_id"))
        if did is MISSING:
            return None, f"ERROR: {path} is missing {ax_name}.controller.config.drive_id."
        ids.append(did)
    if ids != [want_id, want_id]:
        return None, f"ERROR: {path} has drive_id {ids}, but Board {board} needs {want_id} on both axes!"

    # Catch mislabeled archival configs (e.g. odrive/axis3-4.json has drive_id=120)
    for other_board, sigs in KNOWN_BOARD_CALIBRATION.items():
        if other_board == board:
            continue
        for ax_name, (known_off, known_dir) in sigs.items():
            off = _get_nested(clean, (ax_name, "encoder", "config", "offset"))
            direction = _get_nested(clean, (ax_name, "motor", "config", "direction"))
            if isinstance(off, int) and not isinstance(off, bool) and off != 0 and off == known_off and direction == known_dir:
                return None, (
                    f"ERROR: {path} {ax_name} calibration matches Board {other_board} "
                    f"(offset={known_off}, direction={known_dir}), refusing to load onto Board {board}!"
                )

    # Non-overridable hardware safety invariants (--force NEVER bypasses these)
    ov_trip = _get_nested(clean, ("config", "dc_bus_overvoltage_trip_level"))
    if ov_trip is not MISSING:
        if not _is_finite_number(ov_trip) or float(ov_trip) < 25.92:
            return None, (
                f"ERROR: {path} config.dc_bus_overvoltage_trip_level={ov_trip!r} must be >= 25.92 V "
                "(required for 24V active brake clamp margin)."
            )

    for ax_name in ("axis0", "axis1"):
        pp = _get_nested(clean, (ax_name, "motor", "config", "pole_pairs"))
        if pp is not MISSING and (isinstance(pp, bool) or pp != 4):
            return None, f"ERROR: {path} {ax_name}.motor.config.pole_pairs={pp!r} must be 4."
        cpr = _get_nested(clean, (ax_name, "encoder", "config", "cpr"))
        if cpr is not MISSING and (isinstance(cpr, bool) or cpr != 4096):
            return None, f"ERROR: {path} {ax_name}.encoder.config.cpr={cpr!r} must be 4096."
        trav_hi = _get_nested(clean, (ax_name, "controller", "config", "trav_upper_lim"))
        if trav_hi is not MISSING:
            if not _is_finite_number(trav_hi) or float(trav_hi) < 0.0 or float(trav_hi) > 140000.0:
                return None, (
                    f"ERROR: {path} {ax_name}.controller.config.trav_upper_lim={trav_hi!r} "
                    "must be finite and within 0..140000 counts."
                )

    return clean, None


def _axis_is_calibrated(ax) -> bool:
    return bool(
        getattr(ax.motor, "is_calibrated", False)
        or getattr(ax.motor.config, "pre_calibrated", False)
        or getattr(ax.encoder.config, "pre_calibrated", False)
        or getattr(ax.encoder.config, "offset", 0) != 0
    )


def _would_overwrite_axis1_calibration(odrv, wanted: dict) -> bool:
    ax1_want = wanted.get("axis1")
    if not isinstance(ax1_want, dict):
        return False
    ax1 = odrv.axis1
    for path in CALIBRATION_FIELDS:
        want_val = _get_nested(ax1_want, path)
        if want_val is MISSING:
            continue
        cur = ax1
        for attr in path:
            cur = getattr(cur, attr, MISSING)
            if cur is MISSING:
                break
        if cur is MISSING or not same_value(want_val, cur):
            return True
    return False


def _axis_ready_for_startup(ax, ax_want: dict) -> tuple[bool, str]:
    if not getattr(ax.motor, "is_calibrated", False):
        return False, "motor.is_calibrated is False"
    if not getattr(ax.encoder, "is_ready", False):
        return False, "encoder.is_ready is False"
    m_pre = _get_nested(ax_want, ("motor", "config", "pre_calibrated"))
    if m_pre is MISSING:
        m_pre = getattr(ax.motor.config, "pre_calibrated", False)
    if m_pre is not True:
        return False, "motor.config.pre_calibrated is not True"
    e_pre = _get_nested(ax_want, ("encoder", "config", "pre_calibrated"))
    if e_pre is MISSING:
        e_pre = getattr(ax.encoder.config, "pre_calibrated", False)
    if e_pre is not True:
        return False, "encoder.config.pre_calibrated is not True"
    return True, ""


def _startup_enabled_in_wanted(wanted: dict) -> bool:
    return any(
        _get_nested(wanted, (ax_name, "config", "startup_closed_loop_control")) is True
        for ax_name in ("axis0", "axis1")
    )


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
    ap.add_argument("--force", action="store_true", help="Allow overwriting a calibrated Board 5-6 Axis 6 (axis1) ONLY")
    ap.add_argument("--timeout", type=float, default=30.0)
    args = ap.parse_args()

    if not (math.isfinite(args.timeout) and args.timeout > 0.0):
        print(f"ERROR: --timeout must be finite and > 0 (got {args.timeout})")
        return 2
    if args.save and not (args.config or args.safe_idle_boot or args.enable_startup):
        print("ERROR: refusing bare --save without --config, --safe-idle-boot, or --enable-startup.")
        return 2

    wanted: dict = {}
    if args.config:
        try:
            raw_cfg = json.loads(
                args.config.read_text(encoding="utf-8"), parse_int=parse_number, parse_float=parse_number, parse_constant=parse_number
            )
        except (OSError, ValueError) as exc:
            print(f"ERROR: could not read JSON config {args.config}: {exc}")
            return 2
        clean_cfg, err = validate_config(raw_cfg, args.board, args.config)
        if err:
            print(err)
            return 2
        wanted = clean_cfg

    if args.safe_idle_boot or args.enable_startup:
        for ax_name in ("axis0", "axis1"):
            flags = IDLE_BOOT if args.safe_idle_boot else CLOSED_LOOP_BOOT
            wanted.setdefault(ax_name, {}).setdefault("config", {}).update(flags)

    try:
        odrive = _load_odrive()
    except RuntimeError as exc:
        print(f"ERROR: {exc}")
        return 2

    print(f"Connecting to ODrive 0.4.8 over USB (timeout {args.timeout}s)...")
    odrv = odrive.find_any(timeout=args.timeout)
    if odrv is None:
        print("ERROR: No ODrive found over USB before timeout.")
        return 1

    expected = EXPECTED_SERIALS[args.board]
    if odrv.serial_number != expected:
        print(f"ERROR: Connected serial 0x{odrv.serial_number:016x} != expected Board {args.board} (0x{expected:016x})!")
        return 2

    if args.board == "56" and not args.force and args.config and _axis_is_calibrated(odrv.axis1):
        if _would_overwrite_axis1_calibration(odrv, wanted):
            print("ERROR: Board 5-6 axis1 (Axis 6) is already calibrated; refusing to overwrite its calibration without --force.")
            return 2

    if args.enable_startup:
        for ax_name in ("axis0", "axis1"):
            ax = getattr(odrv, ax_name)
            ok, reason = _axis_ready_for_startup(ax, wanted.get(ax_name, {}))
            if not ok:
                print(f"ERROR: refusing --enable-startup because {ax_name} is not ready ({reason}).")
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
            finished = False
            try:
                while time.monotonic() < deadline:
                    time.sleep(0.25)
                    if ax.current_state == 1:
                        finished = True
                        break
                if not finished:
                    print(f"ERROR: {ax_name} index search timed out; commanding IDLE (1) and aborting.")
                    ax.requested_state = 1
                    return 1
            except Exception as exc:
                print(f"ERROR: {ax_name} index search failed ({exc}); commanding IDLE (1) and aborting.")
                ax.requested_state = 1
                return 1
            print(f"  after index search: state={ax.current_state} err={hex(ax.error)} m_err={hex(ax.motor.error)} e_err={hex(ax.encoder.error)} ready={ax.encoder.is_ready} pos={ax.encoder.pos_estimate:.1f}")
            if ax.error != 0 or ax.motor.error != 0 or ax.encoder.error != 0 or not ax.encoder.is_ready:
                print(f"ERROR: {ax_name} index search did not succeed cleanly; aborting before save.")
                return 1
            print(f"  {ax_name} index FOUND! Briefly verifying CLOSED_LOOP_CONTROL (state 8)...")
            cl_ok = False
            try:
                ax.requested_state = 8
                time.sleep(0.6)
                print(f"  in closed loop: state={ax.current_state} err={hex(ax.error)} m_err={hex(ax.motor.error)} pos={ax.encoder.pos_estimate:.1f}")
                cl_ok = ax.current_state == 8 and ax.error == 0 and ax.motor.error == 0 and ax.encoder.error == 0
            finally:
                ax.requested_state = 1
                time.sleep(0.2)
            if not cl_ok:
                print(f"ERROR: {ax_name} closed-loop verification failed; aborting before save.")
                return 1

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
        if odrv is None:
            print("ERROR: ODrive did not reconnect after reboot; flash is unverified.")
            return 1
        print("--- AFTER REBOOT ---")
        print_summary(odrv)
        if odrv.system_stats.uptime >= uptime_before:
            print("ERROR: the board never rebooted, so flash is unverified. Power-cycle it and check again.")
            return 1
        if not odrv.user_config_loaded:
            print("ERROR: the board booted with factory defaults: no saved config was found in flash.")
            return 1
        tolerate_dead_timer = _startup_enabled_in_wanted(wanted) and (float(odrv.system_stats.uptime) >= 24000.0)
        if report_mismatches(odrv, wanted, tolerate_dead_timer=tolerate_dead_timer):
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
