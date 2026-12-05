# Track B: Open-Source ODrive `0.5.6` (`v3.6-24V`) Liberation Plan

**Goal:** Permanently eliminate Insecta's closed binary black box (`0.4.8-dev`) and single shared `460,800`-baud `UART4` bus (`USR-TCP232-T2`) by migrating all three `ODrive v3.6-24V` controllers onto **open-source ODrive `0.5.6`** (recompiled from `chiarelloa`'s modified source for `v3.6-24V`), driven by modern **FlyPT Mover `3.7+`** over EMI-immune per-board serial/Ethernet.

**Recommended timing:** Execute **after Track A** finishes proving all 6 actuators/boards/PSU under full 6-DOF load (the PSU's single `USR-TCP232-T2` bridge is already confirmed healthy and working on Track A).

---

## Critical Hardware Guardrails (Read Before Building!)

1. **NEVER flash the precompiled `.hex` or `.dfu` inside `odrive/wip-6dof-odrive-firmware.zip`** — they were built with `CONFIG_BOARD_VERSION=v3.6-56V`. Sam's boards are **`v3.6-24V`**.
2. **NEVER restore `odrive-config-*.json` from `wip-6dof-odrive-firmware.zip`** — those belong to `chiarelloa`'s 48V / 7-pole-pair / 8192-CPR / 10 mm-pitch rig.
3. **Sam's exact hardware parameters for `0.5.6`:**
   - `CONFIG_BOARD_VERSION=v3.6-24V`
   - `pole_pairs = 4`
   - `cpr = 4096`, `use_index = True`
   - `brake_resistance = 0.47`, `enable_brake_resistor = True`
   - `dc_bus_overvoltage_ramp_start = 25.0`, `ramp_end = 26.0`, `trip_level = 28.0–30.0`, `undervoltage_trip_level = 8.0`
   - `trav_lower_lim = 0.0` turns, **`trav_upper_lim = 34.0` turns** (`34.0 × 15 mm = 510 mm`, NOT `45.0`!)

---

## Step B.1 — Recompile `ODriveFirmware-0.5.6` for `v3.6-24V` *(Already Built & Verified in `build/odrive-0.5.6-24v/`)*

`tools/build_odrive_056_24v.py` automates the entire zero-`tup` cross-compile using Homebrew `arm-none-eabi-gcc`/`arm-none-eabi-objcopy` and has already produced verified binaries:
- `build/odrive-0.5.6-24v/ODriveFirmware_v3.6-24V-0.5.6-dragonfly.bin`
- `build/odrive-0.5.6-24v/ODriveFirmware_v3.6-24V-0.5.6-dragonfly.hex`

What `tools/build_odrive_056_24v.py` builds and verifies automatically:
1. Unpacks `ODriveFirmware-0.5.6-MODIFIED-SRC.tar.gz` (from `odrive/wip-6dof-odrive-firmware.zip`) and compiles all 95 translation units in parallel with `-DHW_VERSION_MAJOR=3 -DHW_VERSION_MINOR=6 -DHW_VERSION_VOLTAGE=24`.
2. Sets Dragonfly-safe default soft travel limits in `Firmware/MotorControl/controller.hpp` (`trav_lower_lim = 0.0f`, `trav_upper_lim = 34.0f` turns = `510 mm` @ `15 mm/turn`).
3. Preserves both community safety patches (`communication/ascii_protocol.cpp:145-150` clamping `p <motor> <pos>` to `[trav_lower_lim, trav_upper_lim]`, and `MotorControl/axis.cpp:157` endstop homing check).
4. **Post-build voltage-divider guard:** Disassembles `vbus_sense_adc_cb` in the compiled ELF and **fails the build** unless the `v3.6-24V` `11.0f` voltage-divider constant (`0x3c113333`) is present (making it impossible to accidentally emit a `56V` image).
5. **Optional Phase B.1b Enhancement (Zero-Hardware Stall Homing):** Because Dragonfly has **no physical endstop switches**, stock `0.5.6` relies on powering on fully retracted (`pos = 0`). With full C++ source compiling cleanly locally, a clean `run_deadstop_homing()` routine can be added later if desired.

---

## Step B.2 — Choose Communications Wiring (Solving ODrive USB EMI)

ODrive v3.6 direct USB is notorious for EMI dropouts under 60–70 A PWM switching. Pick one of three architectures:

| Option | Hardware Needed | Pros | Cons |
|---|---|---|---|
| **Option 1 (Recommended): 3× `USR-TCP232-T2` Ethernet-to-UART + Small 5-Port Switch** | 2 additional ~$10 `USR-TCP232-T2` modules (1 is already inside the PSU housing!) + 5V supply + unmanaged Ethernet switch (same architecture as `chiarelloa` thread 19828) | **Complete galvanic/EMI immunity**, single CAT5 cable to PC, `2 ms` rock-solid streaming, direct `UART A` (`GPIO1/GPIO2`) @ `115200` or `460800` baud | Small wiring harness to split the shared UART4 daisy-chain inside PSU bay |
| **Option 2: Direct USB with ADuM3160 USB Isolators + Ferrite Cables** | 3× USB isolators + shielded ferrite-choked USB cables + powered hub | Fastest to test on the bench; also gives live `odrivetool` access | More clutter; still slightly more EMI-sensitive than Ethernet |
| **Option 3: WYBO Controller (`Will974` / `wybosimu.com`)** | Raspberry Pi + WYBO software | Turnkey Web UI, Ethernet/Wi-Fi bridge, native ODrive 0.5.6 support | Adds third-party Pi controller layer |

---

## Step B.3 — Flash & Configure One Bench Board First (PeterW Workflow)

Follow [kb/procedures/setup-native-odrive-3.6-peterw.md](../kb/procedures/setup-native-odrive-3.6-peterw.md) on **one board (2 actuators disconnected & horizontal)** before touching the other two:

1. Flash `build/odrive-0.5.6-24v/ODriveFirmware_v3.6-24V-0.5.6-dragonfly.bin` via USB DFU (`dfu-util -d 0483:df11 -a 0 -s 0x08000000:leave -D ...`) or ST-Link (`st-flash erase` + `st-flash write`).
2. Restore Sam's pre-generated Track B `0.5.6` JSON (`build/configs/track-b-odrive-0.5.6-24v/dragonfly-056-24v-bench-safe.json` for initial bench bring-up, then `dragonfly-056-24v-full.json` once PIDs are verified — derived from `my_config.json` with `trav_lower_lim = 0.0`, `trav_upper_lim = 34.0`, `input_mode = 3` [`INPUT_MODE_POS_FILTER`], and `startup_homing = False`).
3. Calibrate `axis0` (M0) and `axis1` (M1) separately:
   - `AXIS_STATE_IDLE` → `AXIS_STATE_FULL_CALIBRATION_SEQUENCE` → verify `dump_errors(odrv0)` is clean → set `encoder.config.pre_calibrated = True` AND `motor.config.pre_calibrated = True` → `save_configuration()`.
4. Verify index-search direction on power-up (must move **outward / extending**, never into the bottom hard stop; flip `calibration_lockin.accel` sign if backwards).

---

## Step B.4 — PID Tuning for 15 mm Pitch Ballscrews

15 mm pitch has much lower mechanical advantage than PeterW's/chiarelloa's 10 mm screws, so **do not copy 10 mm PID gains blindly**:

1. Start bench testing with **`vel_integrator_gain = 0`**, `vel_limit = 20.0` turn/s, `current_lim = 40.0 A`.
2. Open `odrivetool` liveplotter:
   ```python
   start_liveplotter(lambda: [odrv0.axis0.encoder.pos_estimate, odrv0.axis0.controller.pos_setpoint])
   ```
3. Command small step moves (`p 0 2.0`, `p 0 5.0`, `p 0 2.0`) over ASCII serial (`115200` baud).
4. Ramp `vel_gain` in +30% steps until oscillation begins, then set `vel_gain` to **50%** of the vibrating value.
5. Ramp `pos_gain` in +30% steps until slight overshoot appears, then back off until critically damped.
6. Set `vel_integrator_gain = 0.5 * bandwidth * vel_gain` (start conservative, e.g., `bandwidth = 5–10 Hz`).
7. Repeat tuning verification **under seated/weighted load** on the assembled rig (gravity loading on 15 mm pitch changes steady-state current significantly; verify `vel_integrator_gain` eliminates sag without hunting).
8. Once dialed in, copy identical PID gains to all 6 axes and raise `current_lim` to `70.0 A` (`current_lim_margin = 8.0 A`) and `vel_limit` to `50.0` turn/s (750 mm/s max).

---

## Step B.5 — FlyPT Mover `3.7+` Profile Setup

Start from PeterW FlyPT 3.6.0 Beta native-ODrive profile and fix the **two critical placeholders** found in our audit:
1. **Replace PeterW's placeholder hexapod geometry** (`1500/105/1150/430`) with the **exact measured dimensions** from Phase 0 (expected ~`L1=1030, L2=125, L3=125, L4=1030, Middle=1025, Range=200–250`, `DislocationByTurn = 15`).
2. **Fix the axis-pair COM/UDP port mapping** to match Sam's physical wiring:
   - Board 1–2: `p 0 <TAxis1a> <13>p 1 <TAxis2a> <13>`
   - Board 3–4: `p 0 <TAxis3a> <13>p 1 <TAxis4a> <13>`
   - Board 5–6: `p 0 <TAxis5a> <13>p 1 <TAxis6a> <13>`
3. Keep output filter cropping safely inside `[0.5 turns, 33.5 turns]` (`[7.5 mm, 502.5 mm]`), backed up by firmware `trav_lower_lim = 0.0` / `trav_upper_lim = 34.0`!
4. Configure **Park / Exit Ramp** in Mover (`NUDStopTime` / smooth park to `0.5 turns`) so the platform lowers gently before cutting power.
