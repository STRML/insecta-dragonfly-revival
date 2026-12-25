#!/usr/bin/env python3
"""
Audit & compare raw 1 MB STM32F405 ODrive flash dumps (Phase 0).

Features:
  1. Extracts firmware version, UART4 baud rate, and hardcoded 64-bit serial lock (0x0219a0).
  2. Byte-diffs code region (0x000000..0x02d5ff) against a reference dump to verify
     whether only the 8-byte serial literal and/or 0x02181a unlock branch differ.
  3. Decodes the latest Sector 10 (0x0c0000) / Sector 11 (0x0e0000) NVM config record
     (drive_id, trav_upper_lim, vel_limit, encoder offsets, motor R/L, current limits).

Usage:
  python3 tools/audit_board_dumps.py odrive/firmware-axis-56.bin
  python3 tools/audit_board_dumps.py odrive/firmware-axis-56.bin odrive/backups/firmware-axis-12-raw.bin odrive/backups/firmware-axis-34-raw.bin
"""

import argparse
import hashlib
import json
import struct
import sys
import tempfile
from pathlib import Path

CODE_SIZE = 0x02D600
LOCK_BRANCH_OFF = 0x02181A
SERIAL_LIT_OFF = 0x0219A0
FW_VER_OFF = 0x02A64F
BRAKE_RES_047 = struct.pack("<f", 0.47)


def decode_nvm_record(sec: bytes, start: int) -> dict:
    if start < 0 or start + 0x330 > len(sec):
        return {"error": "truncated NVM record"}
    buf = sec[start : start + 0x334]

    enable_uart, enable_i2c, enable_ascii_usb = buf[0], buf[1], buf[2]
    brake_res, uv_trip, ov_trip = struct.unpack_from("<fff", buf, 0x04)

    def read_encoder(off: int) -> dict:
        mode, use_idx, pre_cal = buf[off], buf[off + 1], buf[off + 2]
        idx_speed = struct.unpack_from("<f", buf, off + 0x04)[0]
        cpr = struct.unpack_from("<I", buf, off + 0x0C)[0]
        offset = struct.unpack_from("<i", buf, off + 0x10)[0]
        offset_float = struct.unpack_from("<f", buf, off + 0x14)[0]
        calib_range = struct.unpack_from("<f", buf, off + 0x1C)[0]
        bandwidth = struct.unpack_from("<f", buf, off + 0x20)[0]
        return {
            "mode": mode,
            "use_index": bool(use_idx),
            "pre_calibrated": bool(pre_cal),
            "cpr": cpr,
            "offset": offset,
            "offset_float": round(offset_float, 6),
            "idx_search_speed": idx_speed,
            "calib_range": round(calib_range, 6),
            "bandwidth": bandwidth,
        }

    def read_controller(off: int) -> dict:
        control_mode, drive_id = buf[off], buf[off + 1]
        vals = struct.unpack_from("<23f", buf, off + 0x04)
        # Disassembly-verified Controller::Config_t bool offsets (+0x61 is unused/pad)
        b_flags = buf[off + 0x60 : off + 0x66]
        return {
            "control_mode": control_mode,
            "drive_id": drive_id,
            "pos_gain": vals[0],
            "vel_gain": vals[1],
            "vel_integrator_gain": vals[2],
            "vel_limit": vals[3],
            "vel_limit_tolerance": vals[4],
            "vel_ramp_rate": vals[5],
            "current_ramp_rate": vals[6],
            "trav_lower_lim": vals[7],
            "trav_upper_lim": vals[8],
            "duty_cycle_time": vals[9],
            "duty_cycle_peak": vals[10],
            "current_cont": vals[11],
            "current_peak": vals[12],
            "input_bitrate": vals[13],
            "dead_current": vals[14],
            "dead_speed": vals[15],
            "dead_timer": vals[16],
            "dead_lift": vals[17],
            "rpm_gain": vals[19],
            "pitch": vals[20],
            "stroke": vals[21],
            "turns": vals[22],
            "deadstop_calibrate": bool(b_flags[0]),
            "charge_pump_enable": bool(b_flags[2]),
            "duty_cycle_limiter": bool(b_flags[3]),
            "setpoints_in_cpr": bool(b_flags[4]),
            "enable_current_vel_limit": bool(b_flags[5]),
        }

    def read_motor(off: int) -> dict:
        pre_cal = bool(buf[off])
        pole_pairs = struct.unpack_from("<i", buf, off + 0x04)[0]
        cal_cur, res_max_v, phase_l, phase_r = struct.unpack_from("<ffff", buf, off + 0x08)
        direction = struct.unpack_from("<i", buf, off + 0x18)[0]
        motor_type = struct.unpack_from("<i", buf, off + 0x1C)[0]
        cur_lim, req_cur, cur_max, cur_bw, t_lo, t_hi = struct.unpack_from("<ffffff", buf, off + 0x20)
        return {
            "pre_calibrated": pre_cal,
            "pole_pairs": pole_pairs,
            "calibration_current": cal_cur,
            "resistance_calib_max_voltage": res_max_v,
            "phase_inductance": phase_l,
            "phase_resistance": phase_r,
            "direction": direction,
            "motor_type": motor_type,
            "current_lim": cur_lim,
            "requested_current_range": req_cur,
            "current_max": cur_max,
            "current_control_bandwidth": cur_bw,
            "inverter_temp_limit_lower": t_lo,
            "inverter_temp_limit_upper": t_hi,
        }

    return {
        "board_config": {
            "enable_uart": bool(enable_uart),
            "enable_i2c_instead_of_can": bool(enable_i2c),
            "enable_ascii_protocol_on_usb": bool(enable_ascii_usb),
            "brake_resistance": round(brake_res, 4),
            "dc_bus_undervoltage_trip_level": round(uv_trip, 3),
            "dc_bus_overvoltage_trip_level": round(ov_trip, 3),
        },
        "axis0": {
            "encoder": read_encoder(0x110),
            "controller": read_controller(0x180),
            "motor": read_motor(0x250),
        },
        "axis1": {
            "encoder": read_encoder(0x13C),
            "controller": read_controller(0x1E8),
            "motor": read_motor(0x28C),
        },
    }


def inspect_dump(path: Path) -> dict:
    data = path.read_bytes()
    info: dict = {
        "file": str(path),
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "msp": f"0x{struct.unpack_from('<I', data, 0)[0]:08x}" if len(data) >= 4 else "<truncated>",
        "reset_handler": f"0x{struct.unpack_from('<I', data, 4)[0]:08x}" if len(data) >= 8 else "<truncated>",
    }

    if len(data) >= CODE_SIZE:
        fw_ver = tuple(data[FW_VER_OFF : FW_VER_OFF + 4])
        info["fw_version_bytes"] = list(fw_ver)
        info["is_insecta_048"] = (b"deadstop_calibrate" in data[:CODE_SIZE]) and (b"D1 T999" in data[:CODE_SIZE])
        if info["is_insecta_048"]:
            branch_bytes = data[LOCK_BRANCH_OFF : LOCK_BRANCH_OFF + 2]
            serial_u64 = struct.unpack_from("<Q", data, SERIAL_LIT_OFF)[0]
            info["lock_branch_bytes"] = branch_bytes.hex()
            info["lock_status"] = "UNLOCKED (b.n)" if branch_bytes == b"\x12\xe0" else ("LOCKED (beq.n)" if branch_bytes == b"\x12\xd0" else "UNKNOWN")
            info["hardcoded_serial_hex"] = f"0x{serial_u64:016x}"
            info["hardcoded_serial_dec"] = serial_u64

    if len(data) >= 0x100000:
        nvm = {}
        for sec_name, base in [("sector10", 0x0C1000), ("sector11", 0x0E1000)]:
            sec = data[base : base + 0x1F000]
            hits = [i for i in range(4, len(sec) - 4) if sec[i : i + 4] == BRAKE_RES_047]
            if hits:
                last_start = hits[-1] - 4
                nvm[sec_name] = {
                    "record_count": len(hits),
                    "latest_offset": f"0x{base + last_start:06x}",
                    "decoded": decode_nvm_record(sec, last_start),
                }
        info["nvm"] = nvm

    return info


def diff_code(ref_path: Path, other_path: Path) -> bool:
    """Print the code-region diff. Returns False if either dump is too short to compare."""
    a = ref_path.read_bytes()[:CODE_SIZE]
    b = other_path.read_bytes()[:CODE_SIZE]
    if min(len(a), len(b)) < CODE_SIZE:
        print(f"\n[ERROR] Cannot compare {ref_path.name} ({len(a)} code bytes) with {other_path.name} ({len(b)}): need {CODE_SIZE}")
        return False
    diffs = [(i, a[i], b[i]) for i in range(CODE_SIZE) if a[i] != b[i]]
    print(f"\n=== CODE DIFF: {ref_path.name} vs {other_path.name} ({len(diffs)} differing bytes) ===")
    non_serial = [d for d in diffs if not (SERIAL_LIT_OFF <= d[0] < SERIAL_LIT_OFF + 8)]
    non_unlock = [d for d in diffs if not (LOCK_BRANCH_OFF <= d[0] < LOCK_BRANCH_OFF + 2)]
    non_serial_or_unlock = [
        d
        for d in diffs
        if not (SERIAL_LIT_OFF <= d[0] < SERIAL_LIT_OFF + 8)
        and not (LOCK_BRANCH_OFF <= d[0] < LOCK_BRANCH_OFF + 2)
    ]
    for off, ba, bb in diffs[:32]:
        if SERIAL_LIT_OFF <= off < SERIAL_LIT_OFF + 8:
            tag = " [SERIAL LITERAL]"
        elif LOCK_BRANCH_OFF <= off < LOCK_BRANCH_OFF + 2:
            tag = " [UNLOCK BRANCH]"
        else:
            tag = ""
        print(f"  0x{off:06x} (flash 0x{0x08000000 + off:08x}): 0x{ba:02x} -> 0x{bb:02x}{tag}")
    if len(diffs) > 32:
        print(f"  ... ({len(diffs) - 32} more bytes)")
    if not diffs:
        print("  [VERIFIED] Code regions are byte-for-byte identical!")
    elif not non_serial:
        print("  [VERIFIED] ONLY the 8-byte serial literal at 0x0219a0 differs between these two boards!")
    elif not non_unlock:
        print("  [VERIFIED] ONLY the 0x02181a unlock branch differs between these two dumps!")
    elif not non_serial_or_unlock:
        print("  [VERIFIED] ONLY the 0x02181a unlock branch and 8-byte serial literal at 0x0219a0 differ!")
    return True


def _write_json_atomic(path: Path, data: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, allow_nan=False) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tf.write(text)
            tf.flush()
            tmp_path = Path(tf.name)
        tmp_path.replace(path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def main() -> int:
    ap = argparse.ArgumentParser(description="Inspect and diff raw 1 MB ODrive STM32F405 flash dumps")
    ap.add_argument("dumps", nargs="+", type=Path, help="One or more .bin dump files")
    ap.add_argument("--json-out", type=Path, default=None, help="Optional path to save full JSON audit")
    args = ap.parse_args()

    results = []
    for p in args.dumps:
        info = inspect_dump(p)
        results.append(info)
        print(f"\n=== {p} ===")
        print(f"  Size: {info['size']} bytes | SHA-256: {info['sha256'][:16]}...")
        print(f"  MSP: {info['msp']} | Reset_Handler: {info['reset_handler']}")
        print(f"  Insecta 0.4.8-dev: {info.get('is_insecta_048')} | fw_version bytes: {info.get('fw_version_bytes')}")
        if info.get("is_insecta_048"):
            print(f"  Serial Lock: {info['lock_status']} | Hardcoded Serial: {info['hardcoded_serial_hex']} ({info['hardcoded_serial_dec']})")
        for sec_name, sec_info in info.get("nvm", {}).items():
            dec = sec_info["decoded"]
            if "error" in dec:
                print(f"  NVM {sec_name} ({sec_info['record_count']} records, latest @ {sec_info['latest_offset']}): ERROR - {dec['error']}")
                continue
            bc = dec["board_config"]
            a0c, a1c = dec["axis0"]["controller"], dec["axis1"]["controller"]
            a0e, a1e = dec["axis0"]["encoder"], dec["axis1"]["encoder"]
            a0m, a1m = dec["axis0"]["motor"], dec["axis1"]["motor"]
            print(f"  NVM {sec_name} ({sec_info['record_count']} records, latest @ {sec_info['latest_offset']}):")
            print(f"    Board: brake={bc['brake_resistance']}Ω, ov={bc['dc_bus_overvoltage_trip_level']}V, uv={bc['dc_bus_undervoltage_trip_level']}V")
            print(f"    Axis0: drive_id={a0c['drive_id']}, trav_upper={a0c['trav_upper_lim']}, vel_lim={a0c['vel_limit']}, cur_lim/max={a0m['current_lim']}/{a0m['current_max']}A, enc_off={a0e['offset']} ({a0e['offset_float']}), R={a0m['phase_resistance']:.5f}Ω L={a0m['phase_inductance']*1e6:.2f}µH")
            print(f"    Axis1: drive_id={a1c['drive_id']}, trav_upper={a1c['trav_upper_lim']}, vel_lim={a1c['vel_limit']}, cur_lim/max={a1m['current_lim']}/{a1m['current_max']}A, enc_off={a1e['offset']} ({a1e['offset_float']}), R={a1m['phase_resistance']:.5f}Ω L={a1m['phase_inductance']*1e6:.2f}µH")

    compared = [diff_code(args.dumps[0], other) for other in args.dumps[1:]]

    if args.json_out:
        _write_json_atomic(args.json_out, results)
        print(f"\nSaved JSON audit to {args.json_out}")
    return 0 if all(compared) else 1


if __name__ == "__main__":
    sys.exit(main())
