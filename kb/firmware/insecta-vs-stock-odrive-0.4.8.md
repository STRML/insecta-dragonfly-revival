# Insecta `0.4.8-dev` vs. Stock ODrive `fw-v0.4.8` — Complete Firmware Diff & Safety Map

- **Insecta binary analyzed:** `odrive/firmware-axis-56.bin` (`0x08000000`–`0x0802d5ff`, 185,856 bytes `.text`/`.rodata`/`.data`, plus Sectors 10–11 NVM)
- **Stock reference:** `odrive/ODriveFirmware_v3.5-24V-0.4.8.elf` (with full symbols) and upstream `odriverobotics/ODrive` tag `fw-v0.4.8` (`5770b3d9`)
- **Rig context:** 3× ODrive v3.6-24V, 15 mm back-driving ballscrews, zero limit switches, 70 A peak / 40 A cont motors, unified `trav_upper_lim = 140000` counts (512.70 mm), `cpr = 4096`, `pole_pairs = 4`, `turns = 3000` RPM (`vel_limit = 204800` counts/s).
- **Upstream base version:** ODrive `0.4.8-dev` (`fw_version = 0.4.8`, `unreleased = 1` at `0x0802a64f`–`0x0802a652`), branched from `devel` shortly after `fw-v0.4.8` (includes upstream `current_lim_tolerance` / `ERROR_CURRENT_LIMIT_VIOLATION` `0x1000`, which post-date `fw-v0.4.8`).

---

## 1. Exact Function-Level Binary Diff Map

The link order of `firmware-axis-56.bin` matches stock `0.4.8` exactly, so every size delta pinpoints every modified translation unit:

| Module / Function | Stock `0.4.8` Addr (Size) | Insecta Addr (Size) | Divergence |
|---|---|---|---|
| `MX_UART4_Init` (`usart.c`) | `0x08004b14` | `0x08004b1c` | Baud rate changed `115200` → **`460800`** |
| `vbus_sense_adc_cb` (`low_level.cpp`) | `0x0800d488` (104 B) | `0x0800d70c` (136 B) | Snapshots boot `vbus_initial` (`0x200009e4`) while `uptime <= 800 ms`; stores `vbus` into `axes[0].controller+0xa0` |
| `update_brake_current` (`low_level.cpp`) | `0x0800d55c` (168 B) | `0x0800d800` (284 B) | Adds active **80% duty brake-resistor dump clamp** when `vbus > v_ov - (2/3)*(v_ov - v_init)` |
| `Axis::do_checks()` (`axis.cpp`) | `0x0800df70` (132 B) | `0x0800e280` (560 B) | **Major rewrite:** 10 ms undervoltage debounce, **broken overvoltage counter**, automatic boot deadstop stall homing (`dead_timer`), and **150 ms `charge_pump` watchdog** |
| `Axis::do_updates()` (`axis.cpp`) | `0x0800dff4` (28 B) | `0x0800e4b0` (32 B) | Calls `0x08021be4` (`osThreadResume(uart_thread)`) at 8 kHz to eliminate 1 ms UART polling lag |
| `Axis::run_closed_loop_control_loop()` | `0x0800e318` (216 B) | `0x0800e7d8` (216 B) | Logically identical to stock `0.4.8` |
| `Axis::run_state_machine_loop()` | `0x0800e44c` (456 B) | `0x0800e90c` (456 B) | Logically identical to stock `0.4.8` |
| `Motor::FOC_current()` (`motor.cpp`) | `0x0800ede0` (500 B) | `0x0800f2a0` (556 B) | Adds `Id^2 + Iq^2 > (current_lim_tolerance * effective_current_lim())^2` → `ERROR_CURRENT_LIMIT_VIOLATION` (`0x1000`) |
| `Encoder::*` (`encoder.cpp`) | `0x0800f038`–`0x0800fad0` | `0x0800f530`–`0x0800ffc8` | Logically identical to stock `0.4.8` (`run_index_search`, `run_offset_calibration`, `update` unchanged) |
| `Controller::Controller()` (`controller.cpp`) | `0x0800fad0` (56 B) | `0x0800ffc8` (240 B) | Initializes Insecta runtime state (`accel=200000`, `vgain=2.0`, `+0x3c=10.0`, `travel=1.0`, `pause_ticks=1.0`, `vel_ramp_enable=1`, flags) |
| `Controller::update()` (`controller.cpp`) | `0x0800fc64` (664 B) | `0x08010210` (1,844 B) | **Major rewrite (+1,180 B):** travel limit hard bounce & soft taper, modified position mode (`min` speed cap), `1/cpr`-scaled velocity PID, `P 1`/`P 2`/`P 3` state machines, RPM tactile synth, duty-cycle current limiter, 90 °C quadratic thermal derating, integrator anti-windup decay (`0.99`), `CTRL_MODE_TRAJECTORY_CONTROL` removed |
| `save_configuration()` / `load_configuration()` | `0x080104ac` / `0x080106b4` | `0x08010dec` / `0x08010ff4` | Extended NVM struct sizes (818 B total, CRC seed `0xabcc`) |
| `ASCII_protocol_process_line()` | `0x0801df78` | `0x0802060c`–`0x080219b0` | **Complete replacement:** all stock commands (`p`, `q`, `v`, `c`, `t`, `f`, `r`, `w`, `ss`, `se`, `sr`, `i`, `h`) deleted; replaced by `A`, `C`, `E`, `G`, `P`, `T`, `c`, `x` behind hardcoded 64-bit serial check (`0x08021808`) |
| `uart_server_thread()` (`interface_uart.cpp`) | `0x0801e574` | `0x08021a88` | Replaces `osDelay(1)` with `osThreadSuspend(NULL)` (`0x08021ace`), woken at 8 kHz by `Axis::do_updates()` |

---

## 2. Complete Fibre Endpoint-0 & Struct Diff

No stock Fibre properties or RPCs were removed. All additions reside in `Controller`, `Controller::Config_t`, `Motor::Config_t`, and `Encoder::Config_t`.

### 2.1 Added `Controller` Runtime Fields (`this` offsets from `0x080154d8`–`0x08015730`)

| Offset | Type | Fibre Name | Init (`0x0800ffc8`) | Runtime Role (Verified) |
|---|---|---|---|---|
| `+0x28` | `float` | `vel_set` | `0.0` | Ramped velocity setpoint (used when `vel_ramp_enable` is true) |
| `+0x2c` | `float` | `current_set` | `0.0` | Exposed only (not driven in `update`) |
| `+0x30` | `float` | `pos_set` | `0.0` | Exposed only |
| `+0x34` | `float` | `accel` | `200000.0` | Set by `G` (`accel_pct * 1.125 * cpr`); copied to `config_.vel_ramp_rate` on every `A` command |
| `+0x38` | `float` | `vgain` | `2.0` | Set by `G` (`gain_pct * 0.0454545`); position-to-velocity gain in `A` (`vel_cmd = vgain * pos_err`) |
| `+0x3c` | `float` | *(unexposed)* | `10.0` | `resp_gain`: set by `G` (`resp_pct * 0.27972`); feeds `A` `current_ff` (`resp_gain * pos_err * 0.0001`) |
| `+0x4c` | `float` | `bump_` | `0.0` | Exposed; `set_current_setpoint` (`0x080100f4`) writes here instead of `+0x48` (`current_setpoint`)! |
| `+0x54` | `float` | `sim_rpm` | `0.0` | Engine RPM set by `T 48` (`500..18000`, else `0`) |
| `+0x5c` | `float` | `input_dir` | `0.0` | Unused in `update()` |
| `+0x60` | `float` | `rpm_counter` | `0.0` | Half-wave tick counter for RPM square-wave vibration |
| `+0x64` | `float` | `rpm_ticks` | `0.0` | Half-period in 8 kHz ticks (`clamp(240000 / sim_rpm, 0, 1200)`) |
| `+0x68` | `float` | `travel` | `1.0` | Travel multiplier set by `G` (`clamp(travel_pct, 20, 100) * 0.01`) |
| `+0x6c` | `float` | `throttle` | `0.0` | Set by `E2 <val>` (`val * 20.0 + 5.0` for `0 <= val <= 1`, else `0`) |
| `+0x70` | `float` | `speed_ticks` | `0.0` | Unused in `update()` |
| `+0x74` | `float` | `pause_ticks` | `1.0` | Set to `0.25` when `P 1` finishes decaying `vel_limit < 2000` |
| `+0x78` | `float` | `charge_pump` | `0.0` | Incremented `+1.0` per 8 kHz tick in `update()`; trips freeze latch at `>= 1200.0` (**150 ms**) |
| `+0x80` | `float` | `sim_heave` | `0.0` | Unused in `update()` |
| `+0x84` | `float` | `duty_counter` | `0.0` | Thermal duty-cycle integrator (`0..cycles`) |
| `+0x88` | `float` | `current_calc` | `0.0` | `current_cont - |Iq_measured|` |
| `+0x8c` | `float` | `current_range` | `0.0` | `current_peak - current_cont` |
| `+0x90` | `float` | `cycles` | `0.0` | `duty_cycle_time * 960000.0` (`1,440,000` ticks = 180 s at `1.5`) |
| `+0x94` | `uint16` | `crash_count` | `0` | Unused in `update()` |
| `+0xa0` | `float` | *(unexposed)* | `0.0` | Written with `vbus_voltage` by `vbus_sense_adc_cb` (`axes[0]` only) |
| `+0xb0` | `float` | `sway` | `0.0` | Unused in `update()` |
| `+0xbc..+0xc8` | `float[4]` | *(unexposed)* | `0.0` | 4 suspension bump inputs written by `T 100` (on `axes[0]` only), read by `A` |
| `+0xd4` | `uint8` | `rpm_dir` | `0` | RPM vibration polarity (`0` = `+amp`, `1` = `-amp`) |
| `+0xd6` | `uint8` | `speed_dir` | `0` | Unused |
| `+0xd7` | `uint8` | `overspeed_counter` | `0` | Incremented when `vel_limit_tolerance > 0` and `|vel| > tol * vel_lim` |
| `+0xd8` | `float` | `duty_range` | `0.0` | Computed dynamic current limit (`current_cont + (1 - duty_counter/cycles)*current_range`) |
| `+0xdc` | `bool` | `vel_ramp_enable` | `1` | Enables `vel_ramp_rate` slewing in `Controller::update()` (`0x0801037c`) |
| `+0xdd` | `bool` | *(unexposed)* | `0` | **`hold_zero` latch:** when `1` (and `!deadstop_calibrate`), `Axis::do_checks()` forces `set_vel_setpoint(0, 0)` & `sim_rpm = 0` every tick |
| `+0xde` | `bool` | *(unexposed)* | `0` | **`parking` flag:** set by `P 2`; monitors `pos <= trav_lower_lim + dead_lift + 100` then stops & decays integrator |
| `+0xdf` | `bool` | *(unexposed)* | `0` | **`pausing` flag:** set by `P 1`; multiplies `config_.vel_limit *= 0.99` every 8 kHz tick until `< 2000` |
| `+0xe0` | `float` | *(unexposed)* | `0.0` | **`lift_state`:** set `1.0` by `P 3`, transitions to `2.0` once within `±100` counts of center; resets `charge_pump` while `1.0` |
| `+0xe5` | `bool` | *(unexposed)* | `0` | **`deadstop_found`:** latched `1` when `|Iq_measured| > dead_current` during boot deadstop homing |
| `+0xe6` | `bool` | *(unexposed)* | `0` | **`rpm_enable`:** enables RPM tactile vibration (`1` on `P 0`, `A`, `P 3` axis0 only; `0` on `P 1`, `P 2`) |

### 2.2 Added Config Fields & Compile-Time Defaults (`.data` at `0x0802ce8c`)

| Struct & Offset | Type | Field Name | Compile-Time Default | Board 1–2 NVM | Notes |
|---|---|---|---|---|---|
| `controller.config +0x01` | `uint8` | `drive_id` | `120` | `120` | `120` (A1–2), `121` (A3–4), `122` (A5–6), `1..6` (single-axis) |
| `controller.config +0x1c` | `float` | `current_ramp_rate` | `1600.0` | `1600.0` | Unused in `.text` |
| `controller.config +0x20` | `float` | `trav_lower_lim` | `0.0` | `0.0` | Software lower limit (counts) |
| `controller.config +0x24` | `float` | `trav_upper_lim` | `177000.0` | `140000.0` | Software upper limit (counts); Board 5–6 Sector 11 had `177000.0` |
| `controller.config +0x28` | `float` | `duty_cycle_time` | `1.5` | `1.5` | Multiplied by `960000` ticks (180 s window at `1.5`) |
| `controller.config +0x2c` | `float` | `duty_cycle_peak` | `25.0` | `25.0` | Unused in `.text` |
| `controller.config +0x30` | `float` | `current_cont` | `40.0` | `40.0` | Continuous current floor (A); also sets `A` `current_ff` cap `±0.8 * current_cont` |
| `controller.config +0x34` | `float` | `current_peak` | `70.0` | `70.0` | Peak current ceiling (A) written to `motor.config.current_lim` |
| `controller.config +0x38` | `float` | `input_bitrate` | `16.0` | `16.0` | Scaling exponent `2^(-input_bitrate)` for `A` and `x` |
| `controller.config +0x3c` | `float` | `dead_current` | `30.0` | `30.0` | Stall detection threshold `|Iq_measured| > dead_current` |
| `controller.config +0x40` | `float` | `dead_speed` | `-2000.0` | `-2000.0` | Downward deadstop homing velocity (counts/s = `-7.32 mm/s`) |
| `controller.config +0x44` | `float` | `dead_timer` | `24000.0` | `24000.0` | Boot uptime threshold in **ms** (`24.0 s`) before deadstop homing starts |
| `controller.config +0x48` | `float` | `dead_lift` | `150.0` | `150.0` | Target lift-off counts after bottom stall (broken — see §3.1) |
| `controller.config +0x50` | `float` | `rpm_gain` | `0.2` | `2.5` | RPM vibration gain (`G` sets `rpm_pct * 0.05`) |
| `controller.config +0x54` | `float` | `pitch` | `15.0` | `15.0` | Ballscrew pitch (mm/rev), used by `C 4` & `C 8` |
| `controller.config +0x58` | `float` | `stroke` | `600.0` | `600.0` | Nominal stroke (mm), used by `C 4` & `C 8` |
| `controller.config +0x5c` | `float` | `turns` | `3000.0` | `3000.0` | Max motor RPM (`3000/60 * 4096 = 204800` counts/s) |
| `controller.config +0x60` | `bool` | `deadstop_calibrate` | `0` | `0` | Auto-set to `1` during boot (`uptime < dead_timer`) in `Axis::do_checks()` |
| `controller.config +0x62` | `bool` | `charge_pump_enable` | `1` | `1` | Enables 150 ms comms watchdog; forced `1` by every `A` frame |
| `controller.config +0x63` | `bool` | `duty_cycle_limiter` | `1` | `1` | Enables dynamic `current_peak → current_cont` derating |
| `controller.config +0x65` | `bool` | `enable_current_vel_limit` | `1` | `1` | **Dead config flag** (zero references in `.text`) |
| `motor.config +0x24` | `float` | `current_max` | `30.0` | `30.0` | **Dead config field** (zero runtime references; Board 3–4/5–6 had `75.0`) |
| `motor.config +0x38` | `float` | `current_lim_tolerance` | `1.25` | `1.25` | Overcurrent trip ratio in `FOC_current()` (`1.25 * 70 A = 87.5 A`) |
| `encoder.config +0x28` | `float` | `center_offset` | `0.0` | `0.0` | Written by `C 1` with `pos_estimate`; unused in control loop |

---

## 3. Real-World Physical Event Traces

### 3.1 Power-Up / Boot Sequence & Automatic Boot Deadstop Homing

Traced from `odrive_main` (`0x08011560`), `Axis::run_state_machine_loop` (`0x0800e90c`), and `Axis::do_checks` (`0x0800e280`–`0x0800e494`):

1. **`t = 0.0 s` — Hardware init & `osDelay(1500)` (`0x08011746`):**
   - Loads NVM config (`0x08010ff4`), arms brake resistor (`start_adc_pwm` at `0x08011742`), sleeps **1.5 s**.
   - While `system_stats_.fully_booted == false`, `uptime == 0 <= 800`, so `vbus_sense_adc_cb` (`0x0800d72a`) continuously refreshes `vbus_initial` (`0x200009e4`). Once `fully_booted = true` (`0x080117b2`), `vApplicationIdleHook` (`0x080114e4`) sets `uptime = xTaskGetTickCount()` (`1000 Hz`, **1 ms/tick**, `>= 1500 ms`), freezing `vbus_initial`.
2. **`t ≈ 1.5 s` — Startup task chain (`0x0800e944`–`0x0800e990`, stock `0.4.8`):**
   - Both axes enter `AXIS_STATE_STARTUP_SEQUENCE (2)` → `AXIS_STATE_ENCODER_INDEX_SEARCH (6)` → `AXIS_STATE_CLOSED_LOOP_CONTROL (8)`.
   - Index search (`0x0800f668`, identical to stock) spins open-loop at `idx_search_speed = 10.0 rad/s` electrical with `calibration_current = 36.0 A` (up to 1 rev = 15 mm travel) until Z-index is hit, zeroing `shadow_count` (`zero_count_on_find_idx = true`).
   - Upon entering `CLOSED_LOOP_CONTROL (8)` (`0x0800e7d8`), `pos_setpoint = encoder.pos_estimate`. Because saved `control_mode == 2` and `vel_setpoint == 0.0`, the actuator **actively holds zero velocity against gravity** (does not free-fall).
3. **`t ≈ 2 s .. 24.0 s` — Automatic `deadstop_calibrate` arming (`0x0800e312`–`0x0800e334`, `0x0800e3b2`):**
   - `Axis::do_checks()` compares `float(system_stats_.uptime)` (in **ms**) against `controller.config.dead_timer` (**`24000.0` ms = 24.0 s** on Sam's boards; `10000.0` ms = 10.0 s if written by `C 4`).
   - While `uptime < dead_timer` and `current_state == 8 (CLOSED_LOOP_CONTROL)`: **firmware unconditionally sets `controller.config.deadstop_calibrate = 1` (`0x0800e3b4`)** — even though `deadstop_calibrate: false` is saved in NVM!
   - The rig waits in zero-velocity hold until `uptime >= dead_timer` (**24.0 s after power-on**). *(Note: if index search takes longer than `dead_timer`, `deadstop_calibrate` is never armed!)*
4. **`t = 24.0 s` — Automatic Downward Deadstop Stall Search (`0x0800e336`–`0x0800e42a`) — NO `P 3` REQUIRED:**
   - As soon as `uptime >= dead_timer` with `deadstop_calibrate == 1` and `deadstop_found (+0xe5) == 0`:
     - Sets `control_mode = 2` (VELOCITY), `motor.config.current_lim = dead_current + 10.0 = 40.0 A` (`0x0800e3ce` — note `Controller::update` duty-cycle limiter immediately overwrites this back to `current_peak = 70.0 A` when `duty_cycle_limiter == true`!), `sim_rpm = 0`, `charge_pump = 0`, `hold_zero (+0xdd) = 0`, `vel_ramp_enable = 0`.
     - Commands `set_vel_setpoint(dead_speed, 0.0)` = **`-2000.0 counts/s` (`-7.32 mm/s`)**.
     - **Worst-case duration:** From fully extended (`140,000 counts`), driving down at `-2,000 counts/s` takes **70.0 seconds** (35.0 s from mid-stroke; < 0.5 s if already parked).
     - `A` commands arriving during `deadstop_calibrate == 1` are ignored (`0x08020d38`).
   - **Bottom stall detection (`0x0800e400`–`0x0800e42a`):**
     - Triggers when `fabsf(motor.current_control_.Iq_measured) > config_.dead_current` (**`30.0 A`**).
     - Sets `deadstop_found (+0xe5) = 1` and calls **`Encoder::set_linear_count(0)`** (`0x0800f5b8`), zeroing `shadow_count` and `pos_estimate` at the physical bottom stop.
5. **Post-stall lift-off (`0x0800e42c`–`0x0800e47c`) — DOUBLE FIRMWARE BUG:**
   - Immediately on the same tick, sets `control_mode = 3` (POSITION), calls `set_pos_setpoint(dead_lift=150.0, 0.0, 0.0)`, sets `vel_ramp_enable = 0`, tests `pos_estimate >= 150.0` (always false since `pos_estimate` was just zeroed!), and **unconditionally clears `deadstop_calibrate = 0`** (`0x0800e478`).
   - **Bug:** Because `set_pos_setpoint` sets `vel_setpoint = 0.0`, the position-mode velocity cap at `0x0801035c` (see §3.2) clamps `vel_des` to `0.0`! The actuator **never lifts off the 150 counts (`0.55 mm`)**; it sits at `pos = 0` in `control_mode = 3` (where `charge_pump` does not trip) holding zero velocity until `P 3` arrives.

---

### 3.2 `P 3` (Lift to Center) State Machine & Position-Mode Sign Bug

Traced from `P 3` handler (`0x08020ac2`–`0x08020b68`) and `Controller::update` (`0x08010350`–`0x08010372`, `0x0801051a`–`0x08010572`):

- **`P 3` does NOT perform index search or deadstop stall homing** inside ODrive firmware. (Deadstop homing happens automatically at boot after `dead_timer`; `P 3` assumes the encoder is already zeroed at bottom.)
- **State writes on `P 3` (both axes):**
  - `hold_zero (+0xdd) = 0`, `pausing (+0xdf) = 0`, `lift_state (+0xe0) = 1.0f`, `vel_ramp_enable (+0xdc) = 0`, `control_mode = 3` (POSITION).
  - `axis0` only: `rpm_enable (+0xe6) = 1` (omitted on `axis1`, bug at `0x08020b20` vs `0x08020b64`).
  - Target position: `target = 0.5f * config_.trav_upper_lim * controller.travel`
    - At `travel = 1.0` (boot default): `70,000 counts` (256.35 mm)
    - At `travel = 0.4` (GUI default): `28,000 counts` (102.54 mm)
  - Calls `Controller::set_pos_setpoint(s0 = target, s1 = +0.2f * target, s2 = 0.0f)`.
- **Modified position-control law in `Controller::update()` (`0x08010350`–`0x08010370`):**
  ```c
  // Stock 0.4.8: vel_des = vel_setpoint_ + pos_gain * pos_err;
  // Insecta 0.4.8-dev (0x08010350..0x08010370):
  float vel_des = vel_setpoint_;                     // +0.2 * target (from P 3)
  float p_vel   = (pos_setpoint_ - pos_estimate) * config_.pos_gain;
  if (fabsf(p_vel) <= fabsf(vel_des)) {              // 0x08010364 vcmpe + 0x0801036c bhi
      vel_des = p_vel;
  }
  // else: vel_des stays vel_setpoint_ (WITH vel_setpoint_'s SIGN!)
  ```
- **Exact `P 3` lift duration (`pos_gain = 1.0` in `axis1-2.json` / `axis3-4.json`):**
  - First 80% of lift (`0 → 0.8 * target` at constant `+0.2 * target` counts/s): **`4.00 s`** (independent of `trav_upper_lim` and `travel`!).
  - Final 20% exponential tail (`0.8 * target → target - 100`, `τ = 1 / pos_gain = 1.0 s`):
    - At `travel = 40%` (`target = 28,000`): `ln(5600 / 100) / 1.0 = 4.03 s` → **Total: `8.03 s`**
    - At `travel = 100%` (`target = 70,000`): `ln(14000 / 100) / 1.0 = 4.94 s` → **Total: `8.94 s`**
    - *(If `vel_limit` was previously crushed to `~1980 counts/s` by `P 1` without a `G` restore, `P 3` takes **14.1 s** at 40% travel or **35.4 s** at 100% travel!)*
  - While `lift_state (+0xe0) == 1.0f`, `Controller::update()` resets `charge_pump = 0` (`0x0801052e`). Once `pos_estimate ∈ [target - 100, target + 100]`, it transitions `lift_state = 2.0f` (`0x0801056e`).
- **What happens if `A` frames arrive DURING `P 3`:**
  - `A` (`0x08020d38`) ONLY checks `deadstop_calibrate`, **NOT** `lift_state == 1.0f`!
  - An early `A` frame immediately **hijacks** the axis out of `P 3` (`control_mode = 3`) into `control_mode = 2` (VELOCITY) at full `vgain * pos_err` + `current_ff`, aborting the gentle `0.2 * target` lift.
  - Because `gui/server.py` previously used a `6.0 s` lockout that expired **2–3 seconds early** (at `t = 6.0 s` the rig is still `~2.7%` = `760–1,900 counts` below center), any immediate pose/wave command hijacked the tail of `P 3` (since raised to `10.0 s`).
- **CRITICAL SIGN BUG — Issuing `P 3` while `pos_estimate > 1.2 * target`:**
  - If `pos_estimate > 1.2 * target` (e.g., rig is lifted at `heave > 0`, or lifted at `travel = 100%` and `P 3` is re-issued at `travel = 40%`), then `p_vel = (target - pos_estimate) * pos_gain` is **negative** with `|p_vel| > 0.2 * target`.
  - Because `0x08010364` compares magnitudes without copying sign, `vel_des` stays **`+0.2 * target` (POSITIVE — UPWARD)**, driving the actuator **AWAY from center straight into the upper travel limit (`trav_upper_lim + 200`)**!

---

### 3.3 `P 2` (Park), `P 1` (Pause/Freeze), and `P 0` (Resume)

| Command | Handler Addr | Immediate Writes (Both Axes) | Closed-Loop Behavior (`Controller::update` / `Axis::do_checks`) | Side Effects & Traps |
|---|---|---|---|---|
| **`P 2`** (Park) | `0x08020a34`–`0x08020ac0` | `hold_zero=0`, `pausing=0`, `lift_state=0`, `rpm_enable=0`, `control_mode=2`, `set_vel_setpoint(-0.1 * trav_upper_lim, 0)`, `parking (+0xde) = 1` | Descends at `-14,000 counts/s` (`-51.3 mm/s`), linearly tapering via lower-limit taper starting at `pos = 7,000` (`v = 2 * pos`). At `pos <= trav_lower_lim + dead_lift + 100` (`<= 250 counts`, `0.92 mm`), `0x08010814` calls `set_vel_setpoint(0, 0)`, latches **`hold_zero = 1`**, and decays `vel_integrator_current *= 0.9995` (`τ = 0.25 s`) until `< 1.0 A`, then clears `parking = 0`. | **Stays in `CLOSED_LOOP_CONTROL` (never enters `IDLE`)** holding zero velocity gently near bottom. Worst-case park time from top (`140,000`): **~11.2 s** (`9.5 s` linear + `1.67 s` taper); from 40% center: **~3.2 s**. Does NOT restore `vel_limit` if `P 1` ran first! |
| **`P 1`** (Pause / Soft-Stop) | `0x08020a02`–`0x08020a32` | `pausing (+0xdf) = 1`, `rpm_enable = 0`, `lift_state = 0` | Every 8 kHz tick (`0x080104aa`–`0x080104ee`): clears `hold_zero=0`, resets `charge_pump=0`, and executes **`config_.vel_limit *= 0.99f`**. After **461 ticks (57.6 ms)** from `204,800`, `vel_limit` drops `< 2000.0` → sets `pause_ticks = 0.25`, `pausing = 0`, latches **`hold_zero = 1`** (`set_vel_setpoint(0, 0)`). | **DESTRUCTIVELY CRUSHES `config_.vel_limit` to `~1980 counts/s` (0.97% of max)!** Remains stuck at `~1980 counts/s` across `P 0`, `P 2`, and `P 3` until a `G` command restores it! Also sending `P 1` 5× spaced 30 ms apart briefly clears `hold_zero` for 1 tick each time and shaves `vel_limit` further (`~1902`). |
| **`P 0`** (Resume) | `0x080209ce`–`0x080209f0` | `hold_zero (+0xdd) = 0`, `rpm_enable (+0xe6) = 1` | Un-latches `Axis::do_checks()` velocity-zero override. Because `hold_zero` had already written `control_mode = 2` and `vel_setpoint = 0`, **`P 0` itself will NOT jump**. | **Does NOT reset `charge_pump` and does NOT restore `vel_limit`!** If `charge_pump >= 1200` already (from sitting paused/idle), `Axis::do_checks()` immediately re-latches `hold_zero = 1` on the very next 8 kHz tick unless an `A` frame arrives first (or right after). |

---

### 3.4 Comms Loss / Watchdog / Ethernet Unplug / `kill -9`

**Yes — Insecta `0.4.8-dev` has a built-in 150 ms communication watchdog (`charge_pump`), completely separate from ODrive 0.5.x's `watchdog_timeout`:**

- **Counter (`0x08010434`):** Every 8 kHz cycle in `Controller::update()` when `control_mode >= 2`, `charge_pump += 1.0f`.
- **Reset (`0x08020f12`):** Every valid `A <axis> <pos>` frame resets `charge_pump = 0.0f` and forces `config_.charge_pump_enable = 1` (`0x08020f3e`). (`charge_pump` is also held at `0` during `deadstop_calibrate`, `P 1` decel, `P 2` descent, `P 3` lift, and travel-limit bounce.)
- **Trip (`0x0800e35e`–`0x0800e3a2` → `0x0800e47e`):**
  - When `control_mode <= 2` (which includes live `A`-frame velocity mode!), `charge_pump_enable == 1`, `!deadstop_calibrate`, and **`charge_pump >= 1200.0f` (`1200 / 8000 Hz = 150.0 ms`)**:
  - Sets **`hold_zero (+0xdd) = 1`**.
  - On every subsequent tick while `hold_zero == 1`, `Axis::do_checks()` executes `set_vel_setpoint(0.0f, 0.0f)` and `sim_rpm = 0.0f`.
- **Physical outcome on PC freeze / `kill -9` / Ethernet unplug mid-wave:**
  - Within **150 ms** of the last `A` frame, all 6 actuators ramp (`vel_ramp_rate`) to **`0 counts/s`** and **actively hold their current height against gravity** in closed-loop velocity control (they do **not** run away and do **not** free-fall onto the bottom stops).
- **CRITICAL LATCH QUIRK — `A` CANNOT UN-LATCH `hold_zero (+0xdd)`:**
  - Look at every write to `+0xdd` across the binary: `A` (`0x08020bec`–`0x08021016`) **never clears `hold_zero (+0xdd)`**!
  - Once `> 150 ms` passes without an `A` frame (e.g., operator stops moving a slider in `gui/server.py` with continuous streaming off, or sets `stream_hz = 5 Hz` = 200 ms period), `hold_zero` latches `1` and **every subsequent `A` frame is silently overwritten to `vel = 0` on the next 8 kHz tick**.
  - **What clears it** (checked by running the original binary's handlers and `do_checks()` in an emulator, Dec 21, 2026): `A` followed by `P 0`; `P 3`; or a **second** `P 2`. A lone `P 0` or a lone `P 2` sent after `>= 150 ms` of silence re-latches one 8 kHz tick later, because neither resets `charge_pump`. Always send park as `P 2` × 3.

---

### 3.5 ASCII Command Handlers (`A`, `G`, `T`, `E`, `x`, `C`, `c`) — Exact Formulas & Bugs

All commands except `c8` are gated by the single 64-bit serial check at `0x08021808` (`0x0000207835843056` at `0x080219a0` on Board 5–6). Line terminators accepted by `ASCII_protocol_parse_stream` (`0x080219e6`–`0x080219f0`): `\r` (`0x0d`), `\n` (`0x0a`), or `!` (`0x21`). Comments start with `;`, optional trailing `*<xor>` checksum supported.

#### `G %u %f1 %f2 %f3 %f4 %f5 %f6` (`0x0802060c`–`0x08020856`) — **CRITICAL `vel_limit` INVERSION BUG!**

Applies to **both** `axis0` and `axis1` (`%u` is ignored):

| Arg | Stack Slot | Default | Firmware Clamp | Exact Firmware Formula | Target Field |
|---|---|---|---|---|---|
| `%f1` (`VEL_LIM`) | `sp+40` | `0.0` | `[0.0, 100.0]` | **`((turns / 60.0) / (vel_pct * 0.01)) * cpr`** (`vdiv.f32` at **`0x0802068a`**!) | `config_.vel_limit` |
| `%f2` (`ACCEL`) | `sp+52` | `15.0` | `[10.0, 100.0]` | `accel_pct * 1.125 * cpr` | `controller.accel` (`+0x34`) |
| `%f3` (`GAIN`) | `sp+48` | `40.0` | `[0.0, 100.0]` | `gain_pct * 0.045454547` (`1/22`) | `controller.vgain` (`+0x38`) |
| `%f4` (`RESPONSE`) | `sp+44` | `0.0` | `[1.0, 100.0]` | `resp_pct * 0.2797203` (`40/143`) | `controller+0x3c` (`resp_gain`) |
| `%f5` (`RPM_GAIN`) | `sp+36` | `0.0` | `[0.0, 100.0]` | `rpm_pct * 0.05` | `config_.rpm_gain` (`+0x50`) |
| `%f6` (`TRAVEL`) | `sp+28` | `0.0` | **`[20.0, 100.0]`** | `travel_pct * 0.01` (`0.20..1.00`) | `controller.travel` (`+0x68`) |

- **CRITICAL BUG (`0x0802068a: eec7 4a27` = `vdiv.f32 s9, s14, s15`):**
  - Instead of multiplying by `vel_pct * 0.01`, the firmware **DIVIDES** by `vel_pct * 0.01`!
  - `VEL_LIM = 100` → `204,800 counts/s` (1.0×, matches `axis1-2.json` `204800.015625`).
  - `VEL_LIM = 40` (GUI's "safe" default!) → **`512,000 counts/s` (2.5× FASTER than 100%!)**.
  - `VEL_LIM = 10` → **`2,048,000 counts/s` (10× FASTER!)**.
  - `VEL_LIM = 0` → **`+Inf` (infinite velocity limit!)**.
- **Travel floor mismatch:** Firmware clamps `TRAVEL` to **`[20, 100]`** (`0x080206bc`), not `[10, 100]`. Sending `10` silently runs at `20%`.

#### `A %u %f` (`0x08020bec`–`0x08021016`)

- Routed via `axis0.controller.config.drive_id`: `120` → `A 1`/`A 2`, `121` → `A 3`/`A 4`, `122` → `A 5`/`A 6`; `1..6` → single-axis on `axis0`.
- `pos_target = raw_pos * 2^(-input_bitrate) * trav_upper_lim * travel` (`raw_pos` is **not clamped** and **`NaN` propagates unchecked** through `vcmpe`/`bpl`/`bgt` straight into `set_vel_setpoint`!).
- `pos_err = pos_target - encoder.pos_estimate`
- `vel_cmd = clamp(vgain * pos_err, -config_.vel_limit, +config_.vel_limit)`
- `current_ff = clamp(clamp(bump, -4.0, +4.0) * 4.0 + resp_gain * pos_err * 0.0001, -0.8 * current_cont, +0.8 * current_cont)` (bump = `±16 A`, total `current_ff` capped at `±32 A` for `current_cont = 40 A`).
- If `!deadstop_calibrate`: sets `charge_pump = 0`, `rpm_enable = 1`, calls `set_vel_setpoint(vel_cmd, current_ff)` (`control_mode = 2`), sets `vel_ramp_enable = 1`, `config_.vel_ramp_rate = controller.accel`, `config_.charge_pump_enable = 1`.
- Replies `D1 T1010 0 <axis_id> <pct> <vel>`, with two minor bugs: `<pct>` computes `(trav_upper_lim / pos_estimate) * 100` (inverted + `/0` = `inf` at `pos = 0`), and `drive_id = 120/121/122` adds `1/3/5` to an already-global `axis_num` (`0x08021000`–`0x08021016`).

#### `T 48`, `T 100`, `E2` (`0x08020880`–`0x080209a6`)

- `T 48 <rpm> ...`: if `500 <= rpm <= 18000`, writes `sim_rpm = rpm` on both axes; else `0`.
- `T 100 <b0> <b1> <b2> <b3>`: stores 4 floats into `axis0.controller +0xbc..+0xc8` (consumed per-axis in `A`: A1/A6=`b0`, A2/A3=`b1`, A5=`b2`, A4=`b3`, clamped `±4.0` → `±16 A`).
- `E2 <val>`: if `0.0 <= val <= 1.0`, sets `throttle = val * 20.0 + 5.0` on both axes; else `0.0`.
- **Injection into `Controller::update()` (`0x08010572`–`0x08010644`):** When `rpm_enable == 1 && sim_rpm > 50`, injects a square-wave current `±(throttle * clamp(rpm_ticks/300, 0, 2) * rpm_gain * (sim_rpm + 1) * 0.0002)` Amps directly onto `Iq` at frequency `sim_rpm / 60` Hz (min 3.33 Hz). At `6000 RPM`, `throttle = 1.0` (`25.0`), `rpm_gain = 2.5`: **±10.0 A** peak current ripple!

#### `x %u %f %f` (`0x0802169c`–`0x08021788`) — **WRONG UNITS + BROKEN BY POSITION-MODE BUG!**

- `motor` (`0|1`), `pos_arg` (**16-bit `0..65535`**, scaled `trav_upper_lim * 2^(-16) * pos_arg`, NOT raw counts!), `speed_arg` (**motor RPM**, default `500`, scaled `(speed_arg / 60) * cpr`, NOT counts/s!).
- Overwrites `config_.vel_limit = (speed_arg / 60) * cpr` (e.g., `speed = 1000` sets **`68,267 counts/s` = 250 mm/s**; `speed = 5000` sets **`341,333 counts/s` = 167% of max motor RPM**!).
- Calls `set_pos_setpoint(target_counts, 0.0f, 0.0f)` (`vel_setpoint = 0.0f`) and clears `vel_ramp_enable = 0`.
- **Bug:** Because `vel_setpoint = 0.0f` and `0x0801035c` caps `vel_des` by `|vel_setpoint|`, **`x` cannot move the motor at all** — it only switches `control_mode = 3`, overwrites `config_.vel_limit`, and echoes `D1 T1010 0 <motor+1> <pos_est> <vel_est>`.

#### `C 1..8` (`0x0802101c`–`0x080215e6`) & `c8` (`0x080215e8`)

- **No bounds check on `<axis>` index** in `C 2`, `C 3`, `C 4`, `C 7`, `C 8` (must be `0` or `1`; `>= 2` reads/writes out-of-bounds memory).
- `C 1`: forces `axis0` IDLE, `motor_type = 0`, saves `pos_estimate` to `encoder.config.center_offset`, calls `save_configuration()`.
- `C 2 <ax> <pp> <cpr> <use_idx> <duty_t> <ov_v> <i_peak> <i_tol>`: writes motor/encoder/OV/duty/current config (`current_cont = 0.5 * i_peak`).
- `C 3 <ax>`: requests `AXIS_STATE_FULL_CALIBRATION_SEQUENCE (3)`.
- `C 4 <ax> <pitch> <dead_i> <dead_lift> <stroke> <enc_precal> <mot_precal> <did_idx>`: writes geometry/homing, sets **`dead_timer = 10000.0`**, computes **`trav_upper_lim = cpr * (stroke / pitch)`** (would overwrite `140000` with `163840` if `stroke=600, pitch=15`!), sets `pos_gain=4`, `vel_gain=3`, `vel_integrator_gain=100`, `control_mode=3`.
- `C 5`: calls `save_configuration()`. `C 6`: no-op.
- **`C 7 <ax>` (`0x0802151c`) — Exact `D1 T1000` fields:** `D1 T1000 0 <axis> <vbus_V> <Ibus_total_A> <Iq_meas_A> <inv_temp_C> <pos_est> <vel_est>`.
- **`C 8 <ax>` (`0x08021098`) — Exact `D1 T1001` 14 fields:**
  `[0] pole_pairs`, `[1] cpr`, **`[2] encoder.use_index`**, **`[3] int(duty_cycle_time)`**, `[4] int(dc_bus_overvoltage_trip_level)`, `[5] int(pitch)`, `[6] int(current_peak)`, **`[7] motor.current_lim_tolerance`**, `[8] int(dead_current)`, `[9] int(dead_lift)`, **`[10] encoder.pre_calibrated`**, **`[11] motor.pre_calibrated`**, `[12] drive_id_idx` (`0..8`), `[13] int(stroke)`.
- `c8`: replies `D1 T999 0 <serial_number>` (only command allowed when serial lock mismatches).

---

## 4. Faults, Overvoltage, Brake Resistor, Regen & Current Limits

| Mechanism | Stock ODrive `0.4.8` | Insecta `0.4.8-dev` (Exact Behavior & Address) |
|---|---|---|
| **DC Bus Overvoltage Fault (`0x0004`)** | Trips immediately on 1 sample `vbus > dc_bus_overvoltage_trip_level` (`25.0–25.92 V`) | **BROKEN — 100% UNREACHABLE DEAD CODE (`0x0800e2ec`–`0x0800e2f8`)!** Copy-paste bug increments `undervolt_cnt` (`[r4,#76]`) instead of `overvolt_cnt` (`[r4,#80]`), then tests `[r4,#80] > 79` (always `0`). **Overvoltage can NEVER fault an axis!** |
| **DC Bus Undervoltage Fault (`0x0002`)** | Trips immediately on 1 sample `vbus < dc_bus_undervoltage_trip_level` (`8.0 V`) | Debounced to **80 consecutive 8 kHz ticks (10.0 ms)** (`0x0800e2c4`–`0x0800e2d6`). |
| **Active Brake Resistor Dump Clamp** | Only dumps negative `Ibus` proportional to `-Ibus * R_brake / vbus` (max 90% duty) | In `update_brake_current()` (`0x0800d800`–`0x0800d8fc`): computes `margin = (2/3) * (v_ov - v_init)`. If `margin >= 2.0 V` AND `vbus > v_ov - margin` (e.g., `v_init=22 V, v_ov=25.92 V` → `margin=2.61 V` → triggers at **`23.31 V`**!), **slams brake resistor to 80% duty (`high_on=779, low_off=819` of 4096)** regardless of `Ibus`! *(NOTE: with Board 1–2's old factory value `v_ov = 25.0 V` and a 24 V bus at boot, `margin = 0.67 V < 2.0 V` would disable this clamp. Since Dec 2, 2026 the board runs `v_ov = 25.92 V`; at the measured `vbus = 21.447 V` that gives `margin = 2.98 V`, so the clamp is active above `~22.94 V`. See `DEVICE_LOG.md`.)* |
| **Phase Overcurrent & `FOC_current`** | `|I_phB|, |I_phC| > overcurrent_trip_level` → `0x0400` | Adds `Id^2 + Iq^2 > (current_lim_tolerance * effective_current_lim())^2` → `0x1000` (`0x0800f364`). With `current_lim_tolerance = 1.25` and `70 A`, trips at **`87.5 A`**. |
| **Dynamic Duty-Cycle Current Limiter** | None | In `Controller::update()` (`0x08010644`–`0x08010790`): overwrites `motor.config.current_lim = current_peak (70 A)` every tick, integrates over-current above `current_cont (40 A)` over a `duty_cycle_time * 960000` tick (**180 s**) window, and linearly ramps `current_lim` down `70 A → 40 A` once `duty_counter > 10%` of window. |
| **Inverter Thermal Derating** | Linear `thermal_current_lim` from `100 °C → 120 °C` | Keeps stock `100–120 °C` limit PLUS adds quadratic derating at **`>= 90 °C`** (`0x080108b2`–`0x080108e4`): `Iq *= (9000 - 10*T) / T^2` (`0.80×` at `100 °C`, `0.54×` at `120 °C`). |
| **Velocity PID Scaling & Overspeed** | Gains in `A / (counts/s)`; `vel_limit_tolerance = 1.2` default | **Divides `vel_gain` and `vel_integrator_gain` by `cpr (4096)`** (`0x08010496`, `0x08010904`) — never copy Insecta's `vel_gain=5, vel_integrator_gain=100` to stock `0.4.x`! `vel_limit_tolerance = 0.0` in NVM (overspeed fault disabled). Integrator decays `*= 0.99` when saturated (`0x080107c4`). |
| **Software Travel Limits** | None | Hard bounce at `<= trav_lower_lim - 500` (`+7000 counts/s`) and `>= trav_upper_lim + 200` (`-7000 counts/s`) (`0x0801022a`–`0x08010298`), plus smooth linear velocity taper `v <= 2 * dist_to_limit` (`0x080103c6`–`0x08010412`). |

---

## 5. Actionable Firmware-vs-`gui/server.py` Mismatches

> **Status:** Every P0 and P1 mismatch below was fixed in commit `4b30704` (`gui/server.py`, `gui/app.js`, `gui/index.html`, `build/profiles/DragonFly-TrackA-Safe.Mover`) and verified by the stateful safety suite (`tests/test_gui_safety.py`). On Dec 5, 2026, direct hardware inspection also resolved the PSU bridge question in row 1 below: the bridge is a 100% transparent **`USR-TCP232-T2`**, so `gui/server.py` now pins `G 0 100 ...` and sends native atomic 6-line `A 1..6` batches directly over UDP `20108` as well. The table below preserves the original pre-fix audit findings for reference.

Every mismatch below was verified directly against `gui/server.py` (pre-`4b30704`) and the disassembly above:

| Severity | Area | Current `gui/server.py` Behavior | Actual Insecta `0.4.8-dev` Behavior | Required Protection / Fix in `gui/server.py` |
|---|---|---|---|---|
| **P0** | **`G` `vel_limit` inversion bug** (`server.py:360, 1034, 1134, 2028`) | Defaults `vel_limit = 40` (`10..100`) assuming `40%` = slower/safer; sends `G 0 40 ...` directly on CDC (and `40` in UDP `A` frames). | `0x0802068a` executes `vdiv.f32`: `vel_limit = (turns/60)/(vel_pct*0.01)*cpr`. **`40` sets `512,000 counts/s` (2.5× FASTER than `100`!)**; `10` sets `2,048,000` (10×!); `0` sets `+Inf`! | **Pin `G` `vel_limit` to `100` on CDC** (gives `204,800 counts/s`), or warn/block values `< 100` on CDC (`max_slew_u16_per_sec` + `accel` already limit motion speed safely!). Verify whether the PSU UDP bridge passes `<VEL_LIM>` straight into `G` before lowering `<VEL_LIM>` below `100` on UDP too. |
| **P0** | **`P 3` lift lockout too short + re-lift sign bug** (`server.py:1013–1053`) | Sets `lift_ready_at = now + 6.0 s`, and allows clicking `P3 Lift` while already `LIFTED` or `PAUSED`. | At `pos_gain = 1.0`, `P 3` takes **`8.03 s`** (`travel=40%`) to **`8.94 s`** (`travel=100%`) to settle within `±100 counts` (`6.0 s` unlocks early and lets `A` hijack `P 3`). Worse: issuing `P 3` when `pos > 1.2 * center` triggers the **`0x08010364` sign bug** and drives UP into the upper limit! | Increase `P 3` lockout to **`>= 10.0 s`** (and **`>= 36.0 s`** or force `G` restore first if `P 1` ran!). **Forbid `P3 Lift` from `LIFTED`/`PAUSED`** (require `P2 Park` first so `pos <= 250` before `P 3`). |
| **P0** | **`charge_pump` 150 ms watchdog latch** (`server.py:1214–1220, 1989`) | Stops sending `A` frames when `abs(tgt - out) <= 2.0` (when `streaming=False`), and permits `stream_hz` down to `5.0 Hz` (`200 ms`). | In `A` mode (`control_mode = 2`), `> 150 ms` without an `A` frame trips `hold_zero (+0xdd) = 1`. **`A` frames CANNOT clear `hold_zero`** — all future moves are silently ignored until `A` → `P 0`, `P 3`, or a second `P 2`! | On live hardware when `power_state == "LIFTED"`, **keep streaming `A` keepalive frames at `>= 15–20 Hz` (period `<= 67 ms`)**, raise `stream_hz` minimum to **`15.0 Hz`**, and after a `> 120 ms` TX gap send `A`, wait 20 ms, then send `P 0` (a `P 0` sent before the first `A` re-latches). |
| **P0** | **`P 1` crushes `vel_limit` to `~1980 counts/s`** (`server.py:942, 1007, 1067`) | Sends `P 1` on CDC Pause and 5× `P 1` on CDC E-STOP; `P 0` Resume and `P 2` Park do NOT resend `G` afterward. | `P 1` (`0x080104b6`) multiplies `config_.vel_limit *= 0.99` until `< 2000`. Afterward, `P 0`, `P 2`, and `P 3` crawl at `~1980 counts/s` (35–70 s!) until `G` restores `vel_limit`. | On CDC, send `G 0 100 <accel> <gain> <resp> <rpm_gain> <travel>` right before `P 0` Resume, `P 2` Park (if coming from `PAUSED`/`ESTOPPED`), and `P 3` Lift. Also on CDC E-STOP, send `P 1` once (or twice), not 5× over 150 ms, so it doesn't repeatedly toggle `hold_zero`. |
| **P1** | **`x` bench-move unit mismatch & non-functional motion** (`server.py:2053–2067`) | Treats `pos` as `0..40000` raw counts and `speed` as `100..5000` counts/s (default `1000`). | `x` treats `pos` as **16-bit `0..65535`** (`40000` = `85,449 counts`), treats `speed` as **motor RPM** (`1000` = `68,267 counts/s`; `5000` = `341,333 counts/s`!), permanently overwrites `vel_limit`, AND **cannot move the motor** because it passes `vel_setpoint = 0` (`0x0802173a` + `0x0801035c`). | Fix labels/bounds (or remove/replace `x` with bounded CDC `A` moves in Detached Bench Mode) and note that `x` overwrites `config_.vel_limit` in RPM units without moving the shaft. |
| **P1** | **`G` `travel` floor is `20%`, not `10%`** (`server.py:1339, 2022, 2030`) | Clamps `travel` to `[10, 100]`. | `0x080206bc` clamps `TRAVEL` to **`[20.0, 100.0]`** (`0.20..1.00`). Sending `10` executes `20%` (double the expected height/stroke!). | Raise `gui/server.py` `travel` floor from `10` to **`20`** so UI matches physical stroke 1:1. |
| **P1** | **`T1001` (`C 8`) parser field mislabeling** (`server.py:284–319`) | Decodes `vals[2]=calibrated_flag`, `vals[3]=use_index`, `vals[7]=ratio`, `vals[10]=startup_idx`, `vals[11]=startup_cl`. | Actual fields (`0x08021098`): `vals[2]=use_index`, `vals[3]=duty_cycle_time_s`, `vals[7]=current_lim_tolerance`, `vals[10]=encoder_pre_calibrated`, `vals[11]=motor_pre_calibrated`. | Update `parse_insecta_reply()` field names (and add named parsing for `C 7` `T1000`: `axis, vbus_v, ibus_total_a, iq_a, inv_temp_c, pos, vel`). |
| **P1** | **Boot `dead_timer` 24 s automatic homing hazard** (`server.py` startup docs/UI) | Assumes actuators sit idle/parked at boot until operator clicks `P3 Lift`. | **24.0 s after board power-on**, all axes automatically run downward deadstop stall homing at `-2000 counts/s` (up to 70 s from top, 30 A stall threshold). | Surface a clear 25 s boot-homing warning in the GUI whenever connecting shortly after PSU power-on; never command `P 3` until boot deadstop homing finishes. |
| **P2** | **Overvoltage fault disabled + Board 1–2 active clamp gap** (`axis1-2.json` vs `axis3-4.json`) | Relies on ODrive `dc_bus_overvoltage_trip_level = 25.0 V` to trip on regen spikes. | `ERROR_DC_BUS_OVER_VOLTAGE` is **dead code** (`0x0800e2ec`), and `25.0 V` on a 24 V PSU makes `(2/3)*(25.0 - 24.0) = 0.67 V < 2.0 V`, **disabling** Insecta's 80% active brake clamp on Board 1–2! *(Resolved: Board 1–2 now runs `25.92 V`, clamp active above `~22.94 V` at the measured `21.447 V` boot bus.)* | Ensure brake resistors (`0.47 Ω`) are physically connected on all 3 boards; monitor `vbus` via `C 7` / Fibre; consider aligning `dc_bus_overvoltage_trip_level` to `25.92 V` (or `27.0 V` on 24 V boards — check capacitor rating, v3.6-24V uses 35 V caps / 40 V MOSFETs) so the active brake clamp can actually engage if PSU idles around `22–24 V`. |
