# Track A: Revive the Original Insecta `0.4.8-dev` System (Fastest Path)

**Goal:** Get all 6 actuators working evenly and reliably on the existing PSU housing, UDP Ethernet bridge (`255.255.255.255:20108`), and `DragonFly.Mover` — with **zero rewiring** and **zero PID-from-scratch risk** — by unlocking the dumped Insecta `0.4.8-dev` firmware and fixing the configuration bugs found across the three boards.

**Prerequisite:** Complete [Phase 0](./00-hardware-audit-and-bench-prep.md) (backups taken, board serial numbers recorded, bridge UART topology confirmed).

---

## Why Track A Will Succeed Now

Every failure mode Sam hit previously is now accounted for:
1. **Board 5–6 lost Insecta firmware:** We have the intact 185,856-byte Insecta `0.4.8-dev` image inside `odrive/firmware-axis-56.bin`.
2. **Cloning failed silently on other boards:** Fixed by stripping NVM (`0x000000`–`0x02d5ff`) and patching the single serial-number lock (`0x02181a` `12 d0` → `12 e0`, OR writing the target board's 8-byte serial to `0x0219a0`).
3. **Actuators lagged / moved at 20× different speeds:** Unified `vel_limit`, `vel_ramp_rate`, `current_max`, `rpm_gain`, and `trav_upper_lim` across all three boards.
4. **Board 3–4 had `drive_id = 120` (same as Board 1–2):** Corrected to `120` / `121` / `122` (verified against bridge wiring from Phase 0).
5. **Jon's calibration PDF typo (`encoder` twice instead of `motor`):** Corrected so `motor.config.pre_calibrated = True` is actually saved.

---

## Step A.1 — Build Clean Patched Insecta `0.4.8-dev` Firmware Image

Using `tools/patch_insecta_fw.py` (see [04-tooling-and-automation.md](./04-tooling-and-automation.md)):

1. Extract code+rodata only: bytes `0x000000`–`0x02d5ff` (185,856 bytes) from `odrive/firmware-axis-56.bin` (strips Sector 10 & 11 NVM completely).
2. Verify input SHA-256 prefix `ab7ae98a67b75ed9` and verify exact bytes before patching:
   - Offset `0x02181a`: must be `12 d0` (`beq.n 0x08021842`)
   - Offset `0x0219a0`: must be `56 30 84 35 78 20 00 00` (`0x0000207835843056`)
3. Produce **two clean build outputs** under `build/insecta-0.4.8/`:
   - `insecta-0.4.8-unlocked-no-nvm.bin` — patches `0x02181a` from `12 d0` → `12 e0` (`b.n 0x08021842`, works on ANY ODrive v3.6-24V board).
   - *(Optional)* Per-board serial-matched builds (`insecta-0.4.8-board12.bin`, `board34.bin`, `board56.bin`) with `0x0219a0` set to each board's real STM32 serial if we want zero code-flow changes (for Board 5–6 itself, `0x0219a0` already matches `0x0000207835843056`!).
4. Disassemble `0x08021800`–`0x08021848` of the patched `.bin` with `arm-none-eabi-objdump` to verify the patched instruction decodes cleanly as `b.n 0x8021842`.

---

## Step A.2 — Flash Target Board(s) via ST-Link

Start with **Board 5–6** (the board currently running stock firmware):

1. Power OFF 24V; disconnect motor phase wires from Board 5–6 (keep them labeled!).
2. Connect ST-Link V2 to Board 5–6 `J2` SWD header (`SWDIO`, `SWCLK`, `GND`, plus `3.3V` if 24V is OFF).
3. Perform full chip erase and flash `build/insecta-0.4.8/insecta-0.4.8-unlocked-no-nvm.bin` at `0x08000000`:
   ```sh
   st-flash erase
   st-flash --reset write build/insecta-0.4.8/insecta-0.4.8-unlocked-no-nvm.bin 0x08000000
   ```
4. Disconnect ST-Link, power ON 24V (with motors still disconnected!), connect USB, and verify in `odrivetool`:
   - `odrv0.fw_version_major == 0`, `minor == 4`, `revision == 8`, `unreleased == 1`
   - `odrv0.axis0.controller.config.drive_id` exists (confirms Insecta firmware booted!)
   - `odrv0.vbus_voltage` reads ~24 V cleanly
5. Verify UART/USB ASCII unlock with a harmless read-only query (`c8` over serial/CDC should reply `D1 T999 0 <serial_number>`, and `C 0 1` or status query should respond instead of being dropped).

*(Only flash Boards 1–2 and 3–4 if Phase 0 shows their firmware differs or is corrupt; otherwise leave their working `0.4.8-dev` flash alone and only unify their JSON configs.)*

---

## Step A.3 — Standardize Configurations Across All Three Boards

Generate clean, consistent base JSONs (`build/configs/board12-base.json`, `board34-base.json`, `board56-base.json`) where **every non-calibration parameter is identical across all 6 axes**, eliminating the lag/height mismatches found in `kb/hardware/board-inventory-and-configs.md`:

| Parameter | Unified Target Value | Reason |
|---|---|---|
| `axis*.controller.config.drive_id` | Board 1–2: **`120`** · Board 3–4: **`121`** · Board 5–6: **`122`** | Routes `A 1/2`, `A 3/4`, `A 5/6` cleanly *(verify against Phase 0 bridge audit!)* |
| `axis*.controller.config.trav_lower_lim` | `0.0` | Bottom reference |
| `axis*.controller.config.trav_upper_lim` | **`140000.0`** *(or conservative value from Phase 0 physical stroke measurement!)* | Eliminates Board 5–6's +26% `177000` height mismatch (`140000 / 4096 * 15 mm = 512.7 mm`) |
| `axis*.controller.config.vel_limit` | `204800.0` (or `50000.0` for initial bench test!) | Eliminates 20× speed mismatch (`10000` vs `204800`); `G` updates dynamically during runs |
| `axis*.controller.config.vel_ramp_rate` | `460800.0` (or `50000.0` for initial bench test!) | Eliminates 46× accel mismatch |
| `axis*.controller.config.current_cont` / `current_peak` | `40.0 A` / `70.0 A` | Matches Insecta duty-cycle limiter |
| `axis*.motor.config.current_lim` / `current_max` | **`70.0 A`** / **`75.0 A`** | Fixes Board 1–2's `current_max = 30.0 A` torque starvation |
| `axis*.motor.config.pole_pairs` | `4` | Verified across all 6 motors |
| `axis*.motor.config.calibration_current` | `36.0 A` (`resistance_calib_max_voltage = 5.0 V`) | Verified |
| `axis*.encoder.config.cpr` | `4096` (`use_index = True`, `zero_count_on_find_idx = True`) | Verified |
| `axis*.controller.config.pitch` / `stroke` / `turns` | `15.0` / `600.0` / `3000.0` | Verified |
| `axis*.controller.config.rpm_gain` | `0.2` (or `0.0` during bring-up) | Consistent across all 3 boards |
| `config.brake_resistance` | `0.47` | Verified |
| `config.dc_bus_overvoltage_trip_level` | `25.92` | Matches Boards 3–4 & 5–6 (slightly less hair-trigger than `25.0`) |
| `config.enable_uart` / `enable_ascii_protocol_on_usb` | `True` / `True` | Required for bridge + USB debugging |
| `axis*.config.startup_encoder_index_search` | `True` | Matches factory boot |
| `axis*.config.startup_closed_loop_control` | `True` | Matches factory boot |

> **Important:** Restore each board's **own** calibrated `motor.phase_resistance`, `phase_inductance`, `motor.direction`, `encoder.offset`, `encoder.offset_float` — OR better yet, set `pre_calibrated = False` and run a fresh bench calibration on Board 5–6 (and any axis whose wires were touched).

---

## Step A.4 — Bench Calibration of Board 5–6 (Corrected Procedure)

For **Axis 5 (`axis0` / M0)** and **Axis 6 (`axis1` / M1)** — one at a time, actuator **mechanically disconnected, horizontal, extended ~15 cm**:

```python
# In odrivetool (replace axis0 with axis1 for Axis 6):
odrv0.axis0.requested_state = 1   # AXIS_STATE_IDLE
odrv0.axis0.requested_state = 3   # AXIS_STATE_FULL_CALIBRATION_SEQUENCE
# Wait until beep + back-and-forth rotation completes cleanly!
# Check errors MUST all be 0:
dump_errors(odrv0)
# Set BOTH encoder AND motor pre_calibrated (fixing Jon's July 2021 PDF typo!):
odrv0.axis0.encoder.config.pre_calibrated = True
odrv0.axis0.motor.config.pre_calibrated = True
odrv0.save_configuration()
odrv0.reboot()
```

Verify after reboot:
- Axis performs brief index search, enters `AXIS_STATE_CLOSED_LOOP_CONTROL (8)` with `dump_errors(odrv0)` completely clean (`0`).
- Test gentle manual move using Insecta's built-in `x 0 <pos> 500` or `P 3` / `P 2` via USB CDC serial at `460800` baud BEFORE reconnecting to the hexapod!

---

## Step A.5 — UDP Bridge & FlyPT Mover Integration Test

1. Reconnect all 3 ODrives to the internal UART bridge harnesses (keep actuators disconnected/unloaded or follow [03-calibration-and-bringup-checklist.md](./03-calibration-and-bringup-checklist.md) Gate 2 & Gate 3).
2. Connect Ethernet cable from PC to the PSU housing.
3. Wait **>= 25 s after PSU power-on** (automatic boot deadstop homing runs at `t = 24 s`), then run `gui/server.py` (or `tools/udp_rig_test.py` / `build/profiles/DragonFly-TrackA-Safe.Mover` with **`NUDInterval = 5` ms**, **`NUDStartTime = 10000` ms**, and **vdiv-safe tuning `100 40 50 50 0 100`** — keep `VEL_LIM = 100` because `0x0802068a vdiv.f32` makes `< 100` run FASTER, and keep `TRAVEL = 100` to match boot `P3` center!).
4. Verify:
   - `P3\r`: All 6 actuators calibrate index, find bottom deadstop, and rise smoothly in unison to identical center height!
   - Manual Mover sliders (Heave, Pitch, Roll, Sway, Surge, Yaw): Verify every single axis moves in the right direction and matches `Base.png` / `Platform.png` (confirming `drive_id = 120/121/122` and `DragonFly.Mover`'s key rotation!).
   - `P2\r`: All 6 actuators retract smoothly to the parked position without tripping overvoltage or overcurrent!

---

## Exit Criteria for Track A

- [ ] All 3 boards run Insecta `0.4.8-dev` with clean `dump_errors(odrv0)` on boot.
- [ ] All 6 axes lift evenly on `P3` and park evenly on `P2`.
- [ ] All 6 axes respond independently and accurately to FlyPT Mover pose sliders (no mirroring, no lagging axes).
- [ ] 15-minute Assetto Corsa or sine-loop test passes with normal FET/motor/brake-resistor temperatures.
