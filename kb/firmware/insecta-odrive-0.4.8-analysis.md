# Insecta Custom ODrive Firmware (`0.4.8-dev`) — Reverse Engineering Analysis

- **Analyzed binary:** `odrive/firmware-axis-56.bin` (identical SHA-256 `ab7ae98a67b75ed9...` to `odrive/firmware-axis-56.bin`)
- **Dump date:** October 16, 2023 (read back via ST-Link from the Axis 5–6 ODrive v3.6 24V board)
- **Key verdict:** **Sam's dump succeeded completely.** The file is a full, uncorrupted, unencrypted 1 MB STM32F405RGT6 flash dump containing both the custom Insecta firmware AND the dual-bank NVM configuration sectors (Sectors 10 and 11).

---

## Flash Memory Map (`0x08000000` – `0x080FFFFF`)

| File Offset | STM32 Flash Address | Size | Contents (Seen) |
|---|---|---|---|
| `0x000000`–`0x02d5ff` | `0x08000000`–`0x0802d5ff` | 185,856 bytes | Vector table (`MSP=0x20020000`, `Reset_Handler=0x0800c79d`), Thumb-2 firmware code, Fibre endpoint metadata, rodata strings |
| `0x02d600`–`0x0bffff` | `0x0802d600`–`0x080bffff` | — | Erased (`0xFF`) |
| `0x0c0000`–`0x0c16ff` | `0x080c0000`–`0x080c16ff` | 1,689 non-FF bytes | STM32 Sector 10: ODrive NVM config bank A (2 historical saved records) |
| `0x0e0000`–`0x0e19ff` | `0x080e0000`–`0x080e19ff` | 2,526 non-FF bytes | STM32 Sector 11: ODrive NVM config bank B (3 saved records; latest active config at `+0x1680`) |

---

## Exact Upstream Base Version (Seen)

Extracted from the Fibre property literal pool at `0x0801a494`–`0x0801a4ac` pointing into `0x0802a64f`–`0x0802a652`:

- `fw_version_major` (`0x0802a64f`): **`0`**
- `fw_version_minor` (`0x0802a650`): **`4`**
- `fw_version_revision` (`0x0802a651`): **`8`**
- `fw_version_unreleased` (`0x0802a652`): **`1`**
- USB descriptors (`0x029478`, `0x029494`): `ODrive 3.5 CDC Interface` / `ODrive 3.5 Native Interface` (standard for ODrive v0.4.8 builds running on v3.5/v3.6 24V hardware).

Base codebase: **ODrive Firmware `0.4.8-dev`** (matches the stock `odrive/ODriveFirmware_v3.5-24V-0.4.8.hex` reference binary in this repo).

---

## Hardware & Comms Configuration Compiled In (Seen)

- **UART4 baud rate** (`MX_UART4_Init` at `0x08004b1c`): **`460800` baud** (`mov.w r3, #460800`).
  - Matches `DragonFly_Info base/DragonFly.Mover`'s `<DDLBaudRate>460800</DDLBaudRate>`.
  - Stock ODrive 0.4.x/0.5.x defaults to `115200` baud — another reason stock firmware won't talk to Insecta's UART bridge out of the box.
- **Board hardware variant:** `ODrive v3.6-24V` (`dc_bus_undervoltage_trip_level = 8.0V`, `dc_bus_overvoltage_trip_level = 25.0–25.92V`, `brake_resistance = 0.47Ω`).

---

## Custom Insecta Extensions Over Stock ODrive 0.4.8 (Seen)

### 1. Custom `Controller` Runtime Telemetry & State Properties (`0x02a654`–`0x02a7b0`)
- Motion/gain state: `vel_set`, `pos_set`, `current_set`, `accel`, `vgain`, `sway`, `bump_`, `travel`
- Engine RPM / tactile vibration synthesis: `sim_rpm`, `throttle`, `rpm_counter`, `rpm_ticks`, `rpm_dir`, `sim_heave`
- Speed/pause/safety state: `speed_dir`, `speed_ticks`, `pause_ticks`, `charge_pump`, `crash_count`, `overspeed_counter`
- Dynamic thermal/duty-cycle current limiter: `duty_counter`, `duty_range`, `cycles`, `current_calc`, `current_range`, `input_dir`

### 2. Custom `Controller::Config_t` Fields (`0x02a844`–`0x02a95c`, 104-byte struct)
Saved in NVM and exposed over `odrivetool`:

| Struct Offset | Type | Field Name | Purpose (Seen / Inferred) |
|---|---|---|---|
| `+0x00` | `uint8` | `control_mode` | ODrive control mode (2 = velocity, 3 = position) |
| `+0x01` | `uint8` | `drive_id` | Axis-pair router ID (`120` = Axes 1–2, `121` = Axes 3–4, `122` = Axes 5–6; `1..6` = single-axis mode) |
| `+0x20` | `float` | `trav_lower_lim` | Software lower travel limit in encoder counts (`0.0`) |
| `+0x24` | `float` | `trav_upper_lim` | Software upper travel limit in encoder counts (`140000.0` on axes 1–4, `177000.0` on axes 5–6) |
| `+0x28` | `float` | `duty_cycle_time` | Peak-current duration window (`1.5` s) |
| `+0x2c` | `float` | `duty_cycle_peak` | Peak duty threshold (`25.0`) |
| `+0x30` | `float` | `current_cont` | Continuous current limit (`40.0` A) |
| `+0x34` | `float` | `current_peak` | Peak current limit (`70.0` A) |
| `+0x38` | `float` | `input_bitrate` | Incoming axis setpoint resolution in bits (`16.0` → 0..65535) |
| `+0x3c` | `float` | `dead_current` | Stall current threshold for bottom-deadstop homing (`30.0` A) |
| `+0x40` | `float` | `dead_speed` | Downward search speed during deadstop homing (`-2000.0` counts/s) |
| `+0x44` | `float` | `dead_timer` | Deadstop homing timeout/ticks (`24000.0`) |
| `+0x48` | `float` | `dead_lift` | Lift-off distance after hitting bottom deadstop (`150.0` counts) |
| `+0x50` | `float` | `rpm_gain` | Engine RPM vibration amplitude multiplier (`0.2` or `2.5`) |
| `+0x54` | `float` | `pitch` | Ballscrew pitch in mm/rev (`15.0` mm) |
| `+0x58` | `float` | `stroke` | Nominal actuator stroke in mm (`600.0` mm) |
| `+0x5c` | `float` | `turns` | Max motor RPM (`3000.0` RPM → 50 rev/s → 204,800 counts/s at 4096 CPR) |
| `+0x60` | `bool` | `deadstop_calibrate` | Auto-set during boot (`uptime < dead_timer`) in `Axis::do_checks()` |
| `+0x61` | `uint8` | *(unused/pad)* | Padding byte |
| `+0x62` | `bool` | `charge_pump_enable` | Enables 150 ms comms watchdog; forced `1` by every `A` frame |
| `+0x63` | `bool` | `duty_cycle_limiter` | Enables dynamic `current_peak -> current_cont` derating |
| `+0x64` | `bool` | `setpoints_in_cpr` | Feature flag |
| `+0x65` | `bool` | `enable_current_vel_limit` | Dynamic current/velocity limiting flag (dead in `.text`) |

### 3. Additional Custom Fields
- `encoder.config.center_offset` (`0x02b354`)
- `motor.config.current_max` (`0x02b200`)

### 4. Custom ASCII Protocol & Hardcoded Serial-Number Lock
- Stock ODrive ASCII commands (`p`, `v`, `c`, `t`, `r`, `w`, `f`, etc.) were **completely replaced** by Insecta's custom command set (`A`, `C`, `E`, `G`, `P`, `T`, `c`, `x`).
- Every command except `c8` is gated by a **hardcoded 64-bit STM32 serial number check**. See [serial-lock-and-cloning.md](./serial-lock-and-cloning.md) and [protocol-udp-and-uart.md](./protocol-udp-and-uart.md).

---

## Recovered Original Axis 5–6 NVM Configuration (from Sector 11 `+0x1680`)

Even though `odrive/axis5-6.json` (Nov 6, 2025) was later captured after Axis 5–6 was flashed with stock firmware, the original Insecta calibration for Axes 5 & 6 was preserved inside `firmware-axis-56.bin` Sector 11:

| Parameter | Axis 5 (`axis0`) | Axis 6 (`axis1`) |
|---|---|---|
| `controller.config.drive_id` | `122` (`0x7a`) | `122` (`0x7a`) |
| `controller.config.trav_upper_lim` | `177000.0` | `177000.0` |
| `controller.config.vel_limit` | `10000.0` | `10000.0` |
| `controller.config.vel_ramp_rate` | `10000.0` | `10000.0` |
| `controller.config.rpm_gain` | `0.2` | `0.2` |
| `encoder.config.cpr` | `4096` | `4096` |
| `encoder.config.offset` | `4077` | `-3638` |
| `encoder.config.offset_float` | `0.661172` | `0.336312` |
| `motor.config.pole_pairs` | `4` | `4` |
| `motor.config.phase_inductance` | `8.934e-5 H` | `8.787e-5 H` |
| `motor.config.phase_resistance` | `0.03147 Ω` | `0.02930 Ω` |
| `motor.config.current_lim` | `60.0 A` | `60.0 A` |
| `motor.config.current_max` | `75.0 A` | `75.0 A` |
| `config.brake_resistance` | `0.47 Ω` | — |
| `config.dc_bus_overvoltage_trip_level` | `25.92 V` | — |
