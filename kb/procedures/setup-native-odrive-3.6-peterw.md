# PeterW's Native ODrive 3.6 Setup & Tuning Manual ("Project Phoenix")

- **Source documents:**
  - PeterW ODrive 3.6 setup guide (distilled here) (PeterW, May 2024)
  - PeterW May 2024 XSimulator discussion (summarized in `kb/communications/correspondence-technical-summary.md`) (May 17–18, 2024 messages)
  - `my_config.json` (identical to root `my_config.json`)
  - PeterW JSON parameter analysis
- **Applies to:** Migrating the three **ODrive v3.6-24V** boards off Insecta's proprietary firmware onto official ODrive **`0.5.4`** (or `0.5.6`) firmware + FlyPT Mover `3.6.0+`.

---

## Required Tools (Windows / Host PC)
- **STM32 ST-LINK Utility** (or STM32CubeProgrammer) + ST-Link V2 adapter
- **Zadig** (`zadig-2.7.exe`, for libusb/WinUSB driver on ODrive Native Interface)
- **Python 3 / Miniconda** with `odrivetool`
- **FlyPT Mover 3.6.0+ / 3.7+** (supports floating-point Turns output `<TAxisXa>`)

---

## Step A — Preparations (Power MUST be OFF)
1. Disconnect the 3 motor phase wires from the ODrive, and **label all 3 wires (`1, 2, 3` or colors) and their exact terminal sockets** so they are never accidentally swapped later.
2. Connect the ODrive to the 24V power source (keep power **OFF**).
3. Connect USB from the ODrive to your PC.
4. **Disconnect the entire actuator from the simulator and lay it horizontally** so the piston can move freely with zero load.

---

## Step B — Flash Official ODrive 24V Firmware
1. Check existing firmware by powering on and typing `odrv0` in `odrivetool`.
2. Target firmware: official **`ODriveFirmware_v3.6-24V`** (`0.5.4` per PeterW's guide, or our verified Track B recompile `build/odrive-0.5.6-24v/ODriveFirmware_v3.6-24V-0.5.6-dragonfly.bin` with `trav_upper_lim = 34.0` turns for `v3.6-24V`).
   - **NEVER flash a `v3.6-56V` firmware onto Sam's 24V boards.**
3. Flash via USB DFU (`dfu-util`) or ST-Link (`st-flash erase` + `st-flash write`).

---

## Step C — Restore `my_config.json` (or Track B JSON)
1. Start from root `my_config.json` (for `0.5.4`) or our pre-generated Track B configs `build/configs/track-b-odrive-0.5.6-24v/dragonfly-056-24v-bench-safe.json` / `dragonfly-056-24v-full.json` (for `0.5.6`).
2. Power on the ODrive and run:
   ```sh
   odrivetool restore-config my_config.json
   ```
3. Power-cycle the ODrive and reconnect with `odrivetool`.

Key values preloaded in `my_config.json` (extracted from Sam's Insecta JSONs by PeterW in PeterW JSON parameter analysis):
- `motor.config.pole_pairs = 4`
- `motor.config.calibration_current = 36.0`, `current_lim = 70.0`, `requested_current_range = 75.0`, `resistance_calib_max_voltage = 5.0`
- `motor.config.current_control_bandwidth = 1000.0`
- `controller.config.vel_limit = 50.0`, `trap_traj.config.vel_limit = 50.0` turns/s (originally `400` and `200`; 50 turns/s is 750 mm/s at 15 mm pitch)
- `encoder.config.cpr = 4096`, `use_index = True`, `pre_calibrated = False`
- `config.brake_resistance = 0.47`, `enable_brake_resistor = True`
- `config.dc_bus_overvoltage_ramp_start = 25.0`, `ramp_end = 26.0`, `trip_level = 30.0`, `undervoltage_trip_level = 8.0`
- `axis.config.startup_encoder_index_search = True`, `startup_closed_loop_control = True`, `startup_homing = False`
- `controller.config.control_mode = 3` (POSITION_CONTROL), `input_mode = 5` (TRAP_TRAJ) or `3` (POS_FILTER)

---

## Step D — Calibration Sequence (Repeat Separately for `axis0` [M0] and `axis1` [M1])
*(Do NOT mix `axis0` and `axis1` commands!)*

1. With power OFF, **extend the actuator by hand ~10 cm** from fully retracted so it can travel freely in both directions.
2. Power on, launch `odrivetool`, and put the axis into IDLE:
   ```python
   odrv0.axis0.requested_state = AXIS_STATE_IDLE
   ```
3. Run full calibration:
   ```python
   odrv0.axis0.requested_state = AXIS_STATE_FULL_CALIBRATION_SEQUENCE
   ```
   *(Motor will beep and rotate slightly in both directions.)*
4. Mark both encoder and motor pre-calibrated:
   ```python
   odrv0.axis0.encoder.config.pre_calibrated = True
   odrv0.axis0.motor.config.pre_calibrated = True
   ```
5. Save configuration (**axis MUST be in IDLE mode to save!**):
   ```python
   odrv0.save_configuration()
   ```
6. **CRITICAL WARNING:** From this point onward, **NEVER swap any of the 3 motor phase wires**, or the ODrive / brake resistor can overheat or fail violently within seconds.

---

## Step E — Verify Index Search Direction
1. Power OFF the actuator and extend it by hand ~10 cm from fully retracted.
2. Power ON and watch the brief index-search motion:
   - It should search **outward (extending)** rather than slamming into the retracted hard stop!
   - If it moves **inward toward full retraction**, flip the sign of `calibration_lockin.accel` (e.g., `20` → `-20`):
     ```python
     odrv0.axis0.requested_state = AXIS_STATE_IDLE
     odrv0.axis0.config.calibration_lockin.accel = -20
     odrv0.save_configuration()
     ```

---

## Step F — Power-On Zero Position Warning (No Homing Configured)
- Because `startup_homing = False` in `my_config.json`, **every power-on defines the actuator's current position as `0`**.
- **Always power on with every actuator fully retracted!** Once installed on the 6DOF frame, gravity causes the unpowered 15 mm-pitch actuators to settle to full retraction when powered off.

---

## Step G — PID Tuning (Mandatory for 15 mm Pitch Ballscrews)
Starter gains in `my_config.json` (`pos_gain = 15.0`, `vel_gain = 0.166`, `vel_integrator_gain = 0.333`) are placeholders and **must be tuned** on the bench before full-rig use:

1. Start with `vel_integrator_gain = 0` and a conservative `vel_limit`.
2. Confirm stability; reduce gains if vibrating.
3. Increase `vel_gain` by ~30% per step until vibration begins, then back down to **50%** of the vibrating value.
4. Increase `pos_gain` by ~30% per step until overshoot appears, then back down until overshoot disappears.
5. Set `vel_integrator_gain = 0.5 * bandwidth * vel_gain` (where `bandwidth = 1 / settling_time`; e.g., 100 ms settling → 10 Hz → `0.5 * 10 * vel_gain`).
6. Visualize tracking live in `odrivetool`:
   ```python
   start_liveplotter(lambda: [odrv0.axis0.encoder.pos_estimate, odrv0.axis0.controller.pos_setpoint])
   ```
7. Keep one finger on the E-stop / panic switch at all times during initial testing, watching ODrive FETs, brake resistor temperature, and motor temperature.
