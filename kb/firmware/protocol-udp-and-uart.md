# Insecta Dragonfly Wire Protocols (UDP → Bridge → ODrive UART)

- **Sources:**
  - `DragonFly_Info base/DragonFly-Odrive_Based-input-protocol.txt`
  - `DragonFly_Info base/DragonFly.Mover`
  - `kb/communications/correspondence-technical-summary.md`
  - Disassembly of `ASCII_protocol_process_line()` (`0x0802060c`–`0x080219b0`) in `odrive/firmware-axis-56.bin`

---

## Architecture Overview

```
[PC: FlyPT Mover / SimTools / SimNerve]
    │  UDP broadcast 255.255.255.255:20108 (5 ms interval)
    │  (or Serial 460800 8N1)
    ▼
[PSU Housing Bridge: Ethernet-to-UART (likely USR-TCP232-T2 / MCU splitter)]
    │  UART4 @ 460,800 baud (GPIO1/GPIO2, white JST harnesses)
    ▼
[3× ODrive v3.6-24V Boards]
    ├── Board 1–2 (drive_id = 120) -> Axis 1 (M0) & Axis 2 (M1)
    ├── Board 3–4 (drive_id = 121) -> Axis 3 (M0) & Axis 4 (M1)
    └── Board 5–6 (drive_id = 122) -> Axis 5 (M0) & Axis 6 (M1)
```

> **Note:** Port `20108` is the factory default UDP/TCP port of **USR-IOT `USR-TCP232-T2`** Ethernet-to-UART modules. A small green PCB with UART harness wires is visible inside Sam's PSU housing in `photos/06-toroidal-psu-and-bridge-2023.jpg`.

---

## Layer 1: PC-to-Rig Protocol (UDP Port 20108 / Serial 460800)

Documented in `DragonFly-Odrive_Based-input-protocol.txt` and `DragonFly.Mover` (line-terminated with `<13>` = `\r`):

| Command | Meaning |
|---|---|
| `P3<13>` | **Startup / Lift:** Calibrate index, find bottom deadstop, lift platform to center position. |
| `P2<13>` | **Stop / Park:** Lower platform smoothly to parked (retracted) position. |
| `A <Axis1a> <Axis2a> <Axis3a> <Axis4a> <Axis5a> <Axis6a> <RPM> <ACCEL> <VEL_LIM> <ACCEL_LIM> <GAIN> <RESPONSE> <RPM_GAIN> <TRAVEL><13>` | **Live motion + tuning frame** (14 values). |

### Motion Frame Parameter Definitions
- `<Axis1a>`–`<Axis6a>`: 16-bit unsigned actuator targets (`0`–`65535`; center = `32767`).
- `<RPM>`: Engine RPM mapped to a 14-bit value (`0`–`16383`).
- `<ACCELERATOR>`: Throttle position (`0`–`100`), modulates RPM vibration strength.
- `<VEL LIMIT>`: Max speed (`10`–`100`, % of max).
- `<ACCELERATION>`: Max acceleration (`10`–`100`).
- `<GAIN>`: Tracking stiffness (`10`–`100`).
- `<RESPONSE>`: Raw current output scaling (`10`–`100`).
- `<RPM GAIN>`: Engine vibration strength (`0`–`100`).
- `<TRAVEL>`: Travel scale (`10`–`100`, % of `trav_upper_lim`).
- *Jon's recommendation:* Start any new profile with all tuning parameters except Travel at `50`. (`DragonFly.Mover` sends `0 0 100 100 100 100 100 100`.)

---

## Layer 2: ODrive Internal UART4 ASCII Protocol (`firmware-axis-56.bin`, 460,800 baud)

Reverse-engineered directly from the jump table at `0x08021854` (`'A'`..`'x'`). Optional trailing checksum `*<xor>` is supported (`0x080217c4`–`0x08021840`), and `;` starts a comment.

**All commands except `c8` require `serial_number` to match the hardcoded board serial (`0x0000207835843056` on Axis 5–6).**

| Command Format | Handler Address | Behavior (Seen in Disassembly) |
|---|---|---|
| `c%u` | `0x080215e8` | If `%u == 8` (`c8`), responds `D1 T999 0 <serial_number>` (allowed even when serial lock mismatches). |
| `P %u` | `0x080209b0` | Rig power/park state machine (applies to both axes on the board):<br>• `P 0` — Resume / enable motion<br>• `P 1` — Pause / freeze (disable motion, zero output scale)<br>• `P 2` — **Park:** sets `control_mode = 2` (velocity), commands downward velocity `-0.1 * trav_upper_lim` to retract<br>• `P 3` — **Lift to center:** sets `control_mode = 3` (position), commands `0.5 * trav_upper_lim * travel` at speed `0.2 * target`, enables motion |
| `A %u %f` | `0x08020bec` | **Actuator target position** (`%u` = global axis 1..6, `%f` = 16-bit target `0..65535`). Filtered by `axis0.controller.config.drive_id`:<br>• `drive_id == 120` → accepts `A 1` (axis0) & `A 2` (axis1)<br>• `drive_id == 121` → accepts `A 3` (axis0) & `A 4` (axis1)<br>• `drive_id == 122` → accepts `A 5` (axis0) & `A 6` (axis1)<br>• `drive_id == 1..6` → single-axis mode for `A <drive_id>` on axis0<br>Scales target by `2^(-input_bitrate) * trav_upper_lim * travel`, blends `T 100` bump offsets, clamps velocity/current, and updates controller setpoint. |
| `G %u %f %f %f %f %f %f` | `0x0802060c` | **Live tuning update** (6 floats clamped `0..100` mapped from Mover's `<VEL_LIM> <ACCEL> <GAIN> <RESPONSE> <RPM_GAIN> <TRAVEL>`). Dynamically recomputes:<br>• `vel_limit = turns * (1/60) * cpr * (vel_pct / 100)` (at 100%: `3000/60 * 4096 = 204,800 counts/s`)<br>• `accel`, `pos_gain`, `vgain`, `rpm_gain = rpm_pct * 0.05` (`2.5` at 50%), `travel = travel_pct * 0.01` |
| `T %u %f %f %f %f` | `0x08020880` | **Telemetry injection:**<br>• `T 48 <rpm> ...` (`0x30`): sets `sim_rpm` if `500 <= rpm <= 18000` (else `0`) on both axes<br>• `T 100 <f1> <f2> <f3> <f4>` (`0x64`): stores 4 suspension/bump modulation floats into controller offsets `+0xbc..+0xc8` (consumed by `A` command) |
| `E%u %f` | `0x08020934` | **Engine throttle:** if `%u == 2` (`E2 <val>`) and `0.0 <= val <= 1.0`, sets `throttle = val * 20.0 + 5.0` on both axes (else `0`). |
| `C %u %u %f %f %f %f %f %f %f` | `0x0802101c` | **Config read/write & calibration telemetry:** subcommands `1..8` read/update motor/encoder/controller config parameters, save config, and emit `D1 T1001 0 ...` (14 fields) or `D1 T1000 0 ...` (7 fields) status lines (for Insecta's Android/PC configurator). |
| `x %u %f %f` | `0x0802169c` | **Direct test move** (`motor 0|1`, position, speed [default `500`]): sets `control_mode = 3`, moves motor, replies `D1 T1010 0 <axis+1> <pos> <vel>`. |

### Telemetry Response Formats Emitted by Firmware
- `D1 T999 0 %.0f` — Hardware serial number (response to `c8`)
- `D1 T1000 0 %u %0.2f %0.2f %0.2f %0.2f %0.0f %0.0f` — Live status telemetry
- `D1 T1001 0 %i %i %i %i %i %i %i %.2f %i %i %i %i %i %i` — Configuration dump
- `D1 T1010 0 %u %.0f %.0f` / `D1 T1010 0 %u %f %f` — Position/velocity echo
- `invalid command format` / `invalid motor %u` — Error strings
