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
[PSU Housing Bridge: USR-IOT USR-TCP232-T2 (100% transparent Ethernet-to-UART)]
    │  UART4 @ 460,800 baud (GPIO1/GPIO2, white JST harnesses)
    ▼
[3× ODrive v3.6-24V Boards]
    ├── Board 1–2 (drive_id = 120) -> Axis 1 (M0) & Axis 2 (M1)
    ├── Board 3–4 (drive_id = 121) -> Axis 3 (M0) & Axis 4 (M1)
    └── Board 5–6 (drive_id = 122) -> Axis 5 (M0) & Axis 6 (M1)
```

> **Verified on hardware (Dec 5, 2026):** Direct inspection of the green PCB inside Sam's PSU housing confirmed silkscreen **`USR-TCP232-T2`** with zero intervening microcontroller translator. Raw UDP datagrams sent to `255.255.255.255:20108` pass straight through to all 3 ODrives' `UART4` at `460,800` baud!
> - That means Sam's pre-July 2021 `0.4.8-dev` rig expects **Layer 2 native ODrive UART4 ASCII directly over UDP `20108`**: `G 0 100 <accel> <gain> <resp> <rpm_g> <travel>\r`, `P3\r`/`P2\r`/`P0\r`, and `A 1 <u1>\rA 2 <u2>\r...A 6 <u6>\r` (in one atomic 60-byte datagram).
> - The 14-arg `A <a1..a6> ...` string in `DragonFly.Mover` (Layer 1 below) was for a later MCU-translated bridge and is silently dropped by `0.4.8-dev`'s `sscanf("A %u %f")` parser because `a1` (`32767`) does not match `1..6` (`P3`/`P2` still worked because `sscanf("P %u")` accepts no-space `P3`/`P2`).

---

## Layer 1: Legacy MCU-Translated Protocol (Ignored by Sam's Transparent `USR-TCP232-T2`)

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

**On unmodified factory firmware, all commands except `c8` require `serial_number` to match the hardcoded board serial (`0x0000207835843056` on Axis 5–6).** Flashing `build/insecta-0.4.8/insecta-0.4.8-unlocked-no-nvm.bin` (`0x02181a: 12 d0 -> 12 e0`) removes that lock across all boards.

| Command Format | Handler Address | Behavior (Seen in Disassembly) |
|---|---|---|
| `c%u` | `0x080215e8` | If `%u == 8` (`c8`), responds `D1 T999 0 <serial_number>` (allowed even when serial lock mismatches). |
| `P %u` | `0x080209b0` | Rig power/park state machine (applies to both axes on the board):<br>• `P 0` — Resume / clear `hold_zero` latch (does **not** reset `charge_pump` or restore `vel_limit`, so after `>= 150 ms` of silence send an `A` frame first or the latch returns one tick later)<br>• `P 1` — Pause / soft-stop: decays `config_.vel_limit *= 0.99` at 8 kHz until `< 2000` (57.6 ms), then latches `hold_zero = 1` (**permanently crushes `vel_limit` until `G` restores it!**)<br>• `P 2` — **Park:** sets `control_mode = 2` (velocity), descends at `-0.1 * trav_upper_lim` (`-14,000 counts/s`), tapers below `7,000`, stops at `<= 250 counts`, decays integrator, stays in closed loop. After `>= 150 ms` without `A` frames the first `P 2` is swallowed by the latch, so send it 3 times<br>• `P 3` — **Lift to center:** sets `control_mode = 3` (position), commands `0.5 * trav_upper_lim * travel` at speed `+0.2 * target` (`8.0–8.9 s` total). **Sign bug (`0x08010364`):** never call above `1.2 * target` or it drives upward into the upper stop! |
| `A %u %f` | `0x08020bec` | **Actuator target position** (`%u` = global axis 1..6, `%f` = 16-bit target `0..65535`). Filtered by `axis0.controller.config.drive_id`:<br>• `drive_id == 120` → accepts `A 1` (axis0) & `A 2` (axis1)<br>• `drive_id == 121` → accepts `A 3` (axis0) & `A 4` (axis1)<br>• `drive_id == 122` → accepts `A 5` (axis0) & `A 6` (axis1)<br>• `drive_id == 1..6` → single-axis mode for `A <drive_id>` on axis0<br>Scales target by `2^(-input_bitrate) * trav_upper_lim * travel`, blends `T 100` bump offsets, resets 150 ms `charge_pump` watchdog (cannot clear `hold_zero` once tripped!), and updates velocity setpoint. |
| `G %u %f %f %f %f %f %f` | `0x0802060c` | **Live tuning update** (6 floats mapped from `<VEL_LIM> <ACCEL> <GAIN> <RESPONSE> <RPM_GAIN> <TRAVEL>`):<br>• **CRITICAL `vdiv.f32` BUG (`0x0802068a`):** `vel_limit = ((turns/60) / (vel_pct * 0.01)) * cpr` — **divides** instead of multiplies! `100` = `204,800 counts/s`; `40` = `512,000` (2.5× faster); `10` = `2,048,000` (10× faster); `0` = `+Inf`!<br>• `accel = accel_pct * 1.125 * cpr` (`[10, 100]`), `vgain = gain_pct / 22`, `resp_gain = resp_pct * 40/143`, `rpm_gain = rpm_pct * 0.05`, `travel = clamp(travel_pct, 20, 100) * 0.01`. |
| `T %u %f %f %f %f` | `0x08020880` | **Telemetry injection:**<br>• `T 48 <rpm> ...` (`0x30`): sets `sim_rpm` if `500 <= rpm <= 18000` (else `0`) on both axes<br>• `T 100 <f1> <f2> <f3> <f4>` (`0x64`): stores 4 suspension/bump modulation floats into controller offsets `+0xbc..+0xc8` (consumed by `A` command) |
| `E%u %f` | `0x08020934` | **Engine throttle:** if `%u == 2` (`E2 <val>`) and `0.0 <= val <= 1.0`, sets `throttle = val * 20.0 + 5.0` on both axes (else `0`). |
| `C %u %u %f %f %f %f %f %f %f` | `0x0802101c` | **Config read/write & calibration telemetry:** subcommands `1..8` read/update motor/encoder/controller config parameters, save config, and emit `D1 T1001 0 ...` (14 fields) or `D1 T1000 0 ...` (7 fields) status lines (see [insecta-vs-stock-odrive-0.4.8.md](./insecta-vs-stock-odrive-0.4.8.md#35-ascii-command-handlers-a-g-t-e-x-c-c--exact-formulas--bugs) for exact field map). |
| `x %u %f %f` | `0x0802169c` | **Direct test move** (`motor 0|1`, 16-bit `pos 0..65535`, `speed` in **RPM** [default `500`]): overwrites `vel_limit = (speed/60)*cpr`, sets `control_mode = 3` with **`vel_setpoint = 0`** (bugged — cannot move shaft!), replies `D1 T1010 0 <axis+1> <pos> <vel>`. |

### Telemetry Response Formats Emitted by Firmware
- `D1 T999 0 %.0f` — Hardware serial number (response to `c8`)
- `D1 T1000 0 %u %0.2f %0.2f %0.2f %0.2f %0.0f %0.0f` — Live status telemetry
- `D1 T1001 0 %i %i %i %i %i %i %i %.2f %i %i %i %i %i %i` — Configuration dump
- `D1 T1010 0 %u %.0f %.0f` / `D1 T1010 0 %u %f %f` — Position/velocity echo
- `invalid command format` / `invalid motor %u` — Error strings
