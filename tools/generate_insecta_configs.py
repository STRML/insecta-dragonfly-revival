#!/usr/bin/env python3
"""
Generate unified, verified ODrive JSON configurations for both Track A (Insecta 0.4.8-dev)
and Track B (Open-Source ODrive 0.5.6 on v3.6-24V).

Track A fixes every discrepancy uncovered in the forensic audit:
  - Sets unique drive_id per board: Board 1-2 = 120, Board 3-4 = 121, Board 5-6 = 122
  - Unifies trav_upper_lim = 140000.0 (~512.7 mm @ 15 mm pitch) across all 6 axes
  - Unifies vel_limit, vel_ramp_rate, current_lim = 70A, current_max = 75A, rpm_gain = 0.2
  - Unifies dc_bus_overvoltage_trip_level = 25.92V, brake_resistance = 0.47 Ohm
  - Preserves each board's own calibrated motor R/L + encoder offsets where available,
    or resets pre_calibrated = False for fresh bench calibration (--uncalibrated)
  - Emits both normal and --bench-safe (reduced speed/current) variants!

Track B builds a clean v3.6-24V ODrive 0.5.6 template from PeterW's my_config.json
with trav_lower_lim = 0.0 and trav_upper_lim = 34.0 turns added (never any 48V/7PP values!).

Usage:
  python3 tools/generate_insecta_configs.py
"""

import argparse
import copy
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = REPO_ROOT / "build" / "configs"


def unify_insecta_048(template: dict, drive_id: int, bench_safe: bool, uncalibrated: bool) -> dict:
    cfg = copy.deepcopy(template)

    # Board-level settings
    cfg["config"]["brake_resistance"] = 0.47
    cfg["config"]["dc_bus_undervoltage_trip_level"] = 8.0
    cfg["config"]["dc_bus_overvoltage_trip_level"] = 25.92
    cfg["config"]["enable_uart"] = True
    cfg["config"]["enable_i2c_instead_of_can"] = False
    cfg["config"]["enable_ascii_protocol_on_usb"] = True

    for ax_name in ("axis0", "axis1"):
        ax = cfg[ax_name]
        # Axis startup flags
        ax["config"]["startup_motor_calibration"] = False
        ax["config"]["startup_encoder_offset_calibration"] = False
        ax["config"]["startup_encoder_index_search"] = True
        ax["config"]["startup_closed_loop_control"] = True
        ax["config"]["startup_sensorless_control"] = False

        # Controller unified parameters
        cc = ax["controller"]["config"]
        cc["drive_id"] = drive_id
        cc["control_mode"] = 3  # Position control (P3 sets 3, P2 sets 2)
        cc["trav_lower_lim"] = 0.0
        cc["trav_upper_lim"] = 140000.0  # 34.18 turns * 15 mm = 512.7 mm
        cc["pitch"] = 15.0
        cc["stroke"] = 600.0
        cc["turns"] = 3000.0
        cc["input_bitrate"] = 16.0
        cc["pos_gain"] = 1.0
        cc["vel_gain"] = 5.0
        cc["vel_integrator_gain"] = 100.0
        cc["vel_limit"] = 50000.0 if bench_safe else 204800.0
        cc["vel_limit_tolerance"] = 0.0
        cc["vel_ramp_rate"] = 50000.0 if bench_safe else 460800.0
        cc["current_ramp_rate"] = 1600.0
        cc["current_cont"] = 30.0 if bench_safe else 40.0
        cc["current_peak"] = 45.0 if bench_safe else 70.0
        cc["duty_cycle_limiter"] = True
        cc["duty_cycle_time"] = 1.5
        cc["duty_cycle_peak"] = 25.0
        cc["charge_pump_enable"] = True
        cc["enable_current_vel_limit"] = True
        cc["deadstop_calibrate"] = False
        cc["dead_current"] = 30.0
        cc["dead_speed"] = -2000.0
        cc["dead_timer"] = 24000.0
        cc["dead_lift"] = 150.0
        cc["rpm_gain"] = 0.0 if bench_safe else 0.2
        cc["setpoints_in_cpr"] = False

        # Motor unified parameters
        mc = ax["motor"]["config"]
        mc["motor_type"] = 0
        mc["pole_pairs"] = 4
        mc["calibration_current"] = 36.0
        mc["resistance_calib_max_voltage"] = 5.0
        mc["current_control_bandwidth"] = 1000.0
        mc["current_lim"] = 45.0 if bench_safe else 70.0
        mc["current_max"] = 45.0 if bench_safe else 75.0
        mc["requested_current_range"] = 75.0
        mc["inverter_temp_limit_lower"] = 100.0
        mc["inverter_temp_limit_upper"] = 120.0

        # Encoder unified parameters
        ec = ax["encoder"]["config"]
        ec["mode"] = 0
        ec["cpr"] = 4096
        ec["use_index"] = True
        ec["zero_count_on_find_idx"] = True
        ec["bandwidth"] = 1000.0
        ec["enable_phase_interpolation"] = True
        ec["idx_search_speed"] = 10.0

        if uncalibrated:
            mc["pre_calibrated"] = False
            ec["pre_calibrated"] = False
            ec["offset"] = 0
            ec["offset_float"] = 0.0

    return cfg


def build_track_b_056(peter_cfg: dict, bench_safe: bool) -> dict:
    cfg = copy.deepcopy(peter_cfg)

    # Assert 24V hardware invariants
    cfg["config"]["brake_resistance"] = 0.47
    cfg["config"]["enable_brake_resistor"] = True
    cfg["config"]["dc_bus_undervoltage_trip_level"] = 8.0
    cfg["config"]["dc_bus_overvoltage_ramp_start"] = 25.0
    cfg["config"]["dc_bus_overvoltage_ramp_end"] = 26.0
    cfg["config"]["dc_bus_overvoltage_trip_level"] = 28.0
    cfg["config"]["enable_dc_bus_overvoltage_ramp"] = True
    cfg["config"]["uart_a_baudrate"] = 115200

    for ax_name in ("axis0", "axis1"):
        ax = cfg[ax_name]
        ax["config"]["startup_motor_calibration"] = False
        ax["config"]["startup_encoder_offset_calibration"] = False
        ax["config"]["startup_encoder_index_search"] = True
        ax["config"]["startup_closed_loop_control"] = True
        ax["config"]["startup_homing"] = False  # No physical endstops installed

        cc = ax["controller"]["config"]
        cc["control_mode"] = 3  # POSITION_CONTROL
        cc["input_mode"] = 3    # INPUT_MODE_POS_FILTER (smoother for Mover streaming)
        cc["input_filter_bandwidth"] = 10.0 if bench_safe else 20.0
        cc["trav_lower_lim"] = 0.0
        cc["trav_upper_lim"] = 34.0  # 34 turns * 15 mm/turn = 510 mm safe stroke!
        cc["vel_limit"] = 20.0 if bench_safe else 50.0  # 50 turn/s = 3000 RPM = 750 mm/s
        cc["vel_limit_tolerance"] = 1.2
        # Conservative starter PID gains (MUST be tuned per plans/02-track-b-open-source-odrive-0.5.6.md!)
        cc["pos_gain"] = 10.0 if bench_safe else 15.0
        cc["vel_gain"] = 0.166
        cc["vel_integrator_gain"] = 0.0 if bench_safe else 0.333

        mc = ax["motor"]["config"]
        mc["pole_pairs"] = 4
        mc["calibration_current"] = 36.0
        mc["resistance_calib_max_voltage"] = 5.0
        mc["current_control_bandwidth"] = 1000.0
        mc["current_lim"] = 40.0 if bench_safe else 70.0
        mc["current_lim_margin"] = 8.0
        mc["requested_current_range"] = 75.0
        mc["pre_calibrated"] = False

        ec = ax["encoder"]["config"]
        ec["mode"] = 0
        ec["cpr"] = 4096
        ec["use_index"] = True
        ec["pre_calibrated"] = False

    return cfg


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate unified Track A and Track B ODrive JSON configs")
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = ap.parse_args()

    a12_src = json.loads((REPO_ROOT / "odrive" / "axis1-2.json").read_text())
    a34_src = json.loads((REPO_ROOT / "odrive" / "axis3-4.json").read_text())
    peter_src = json.loads((REPO_ROOT / "my_config.json").read_text())

    track_a_dir = args.out_dir / "track-a-insecta-0.4.8"
    track_b_dir = args.out_dir / "track-b-odrive-0.5.6-24v"
    track_a_dir.mkdir(parents=True, exist_ok=True)
    track_b_dir.mkdir(parents=True, exist_ok=True)

    outputs = [
        # Board 1-2: preserves original axis1-2 motor/encoder calibration
        (track_a_dir / "board12-unified.json", unify_insecta_048(a12_src, 120, bench_safe=False, uncalibrated=False)),
        (track_a_dir / "board12-bench-safe.json", unify_insecta_048(a12_src, 120, bench_safe=True, uncalibrated=False)),
        # Board 3-4: fixes drive_id 120 -> 121 while preserving original axis3-4 motor/encoder calibration
        (track_a_dir / "board34-unified.json", unify_insecta_048(a34_src, 121, bench_safe=False, uncalibrated=False)),
        (track_a_dir / "board34-bench-safe.json", unify_insecta_048(a34_src, 121, bench_safe=True, uncalibrated=False)),
        # Board 5-6: uncalibrated (run fresh Gate 2 bench calibration after reflashing 0.4.8-dev!)
        (track_a_dir / "board56-uncalibrated.json", unify_insecta_048(a34_src, 122, bench_safe=False, uncalibrated=True)),
        (track_a_dir / "board56-bench-safe-uncalibrated.json", unify_insecta_048(a34_src, 122, bench_safe=True, uncalibrated=True)),
        # Track B (0.5.6 v3.6-24V): clean starter configs
        (track_b_dir / "dragonfly-056-24v-bench-safe.json", build_track_b_056(peter_src, bench_safe=True)),
        (track_b_dir / "dragonfly-056-24v-full.json", build_track_b_056(peter_src, bench_safe=False)),
    ]

    for path, obj in outputs:
        path.write_text(json.dumps(obj, indent=2) + "\n")
        print(f"Wrote {path.relative_to(REPO_ROOT)}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
