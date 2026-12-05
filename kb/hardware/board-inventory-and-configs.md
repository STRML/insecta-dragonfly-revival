# Board-by-Board Inventory, Config Audit & Root Cause of Actuator Lag/Failure

This audit compares every saved ODrive configuration in the repository across all three boards — including the **original Axis 5–6 configuration recovered from Sector 11 NVM** inside `odrive/firmware-axis-56.bin`.

---

## Master Comparison of All Three Boards

| Parameter | Board 1–2 (`odrive/axis1-2.json`, Oct 15 2023) | Board 3–4 (`odrive/axis3-4.json`, Oct 15 2023) | Board 5–6 **Original NVM** (`firmware-axis-56.bin` Sec 11, Oct 16 2023) | Board 5–6 **Later Stock Dump** (`odrive/axis5-6.json`, Nov 6 2025) |
|---|---|---|---|---|
| **Firmware** | Insecta `0.4.8-dev` | Insecta `0.4.8-dev` | Insecta `0.4.8-dev` (Serial lock: `0x0000207835843056`) | Stock ODrive `0.4.x` (missing all Insecta keys!) |
| **`drive_id`** | **`120`** (Axes 1–2) | **`120`** (**BUG? Should be `121` for Axes 3–4!**) | **`122`** (Axes 5–6) | *(absent — stock FW)* |
| **`control_mode`** | `2` (velocity) | `2` (velocity) | `3` (position) | `2` (velocity) |
| **`trav_upper_lim`** | `140,000` (~512.7 mm) | `140,000` (~512.7 mm) | **`177,000`** (~648.2 mm — **+26% mismatch!**) | *(absent)* |
| **`vel_limit`** | `204,800.0` counts/s | **`10,000.0`** counts/s (**20× slower!**) | **`10,000.0`** counts/s (**20× slower!**) | `10,000.0` counts/s |
| **`vel_ramp_rate`** | `460,800.0` | **`10,000.0`** (**46× slower!**) | **`10,000.0`** (**46× slower!**) | `10,000.0` |
| **`rpm_gain`** | `2.5` | `0.2` | `0.2` | *(absent)* |
| **`motor.current_lim`** | `70.0 A` | `70.0 A` | `60.0 A` | `70.0 A` |
| **`motor.current_max`** | **`30.0 A`** | `75.0 A` | `75.0 A` | *(absent)* |
| **`overvoltage_trip`** | `25.0 V` | `25.92 V` | `25.92 V` | `25.92 V` |
| **`brake_resistance`** | `0.47 Ω` | `0.47 Ω` | `0.47 Ω` | `0.47 Ω` |
| **`axis0.encoder.offset`** | `-1539` (`-0.3076`) | `3733` (`+1.0483`) | `4077` (`+0.6612`) | `3733` *(copied from axis3-4.json!)* |
| **`axis1.encoder.offset`** | `-3674` (`-0.2200`) | `-4014` (`+0.3851`) | `-3638` (`+0.3363`) | `-4014` *(copied from axis3-4.json!)* |
| **`axis0.motor.direction`** | `-1` | `1` | `1` | `1` *(copied from axis3-4.json!)* |
| **`axis1.motor.direction`** | `-1` | `-1` | `0`? *(verify on hardware)* | `-1` *(copied from axis3-4.json!)* |
| **`axis0.motor R / L`** | `0.03275 Ω` / `91.66 µH` | `0.03237 Ω` / `90.69 µH` | `0.03147 Ω` / `89.34 µH` | *(identical to axis3-4.json)* |
| **`axis1.motor R / L`** | `0.03009 Ω` / `86.76 µH` | `0.02965 Ω` / `85.24 µH` | `0.02930 Ω` / `87.87 µH` | *(identical to axis3-4.json)* |

---

## Forensic Root-Cause Findings (Why the Rig Misbehaved)

This table directly explains every symptom Sam reported over 4+ years:

1. **"One of the ODrive 3.6s lost its firmware / reflashing stock firmware doesn't accept commands":**
   - Stock ODrive firmware runs UART at `115200` baud and expects standard ODrive ASCII (`p 0 ...`), whereas Insecta's bridge talks at `460800` baud using Insecta's custom `P3`/`P2`/`A`/`G`/`T`/`E` protocol.
   - Cloning `firmware-axis-56.bin` to another board also silently ignored every command because of the hardcoded serial-number check (`0x0000207835843056` at `0x0219a0`).
2. **"Some actuators would lag / move slowly":**
   - `axis1-2.json` had `vel_limit = 204,800` and `vel_ramp_rate = 460,800` (from receiving a `G` 100% tuning packet before saving), while `axis3-4.json` and `axis5-6` had `vel_limit = 10,000` (**20× slower**) and `vel_ramp_rate = 10,000` (**46× slower**) saved in NVM!
   - Meanwhile `axis1-2.json` had `motor.current_max = 30.0 A` (less than half of `75.0 A` on boards 3–4 and 5–6), starving Axes 1–2 of peak torque.
3. **"Axes wouldn't raise evenly / didn't always raise all six":**
   - `axis3-4.json` had **`drive_id = 120`** (the same ID as Board 1–2!) instead of **`121`**, AND Board 5–6 had **`trav_upper_lim = 177,000`** instead of **`140,000`** (causing Axes 5–6 to target a 26% higher center point on `P3`!).
   - Furthermore, `odrive/axis5-6.json` (Nov 2025) contains the exact encoder offsets and motor R/L of `axis3-4.json` (meaning `axis3-4.json` was restored onto the stock-flashed board 5–6, which won't match Motors 5–6's physical encoder offsets!).
4. **Jon's July 2021 Calibration PDF Typo:**
   - Steps 5c and 6c of `Actuator calibration procedure - July 2021.pdf` mistakenly wrote `encoder.config.pre_calibrated = 1` twice instead of `motor.config.pre_calibrated = 1`.

---

## Live Post-Revival Status (December 2–5, 2026)

All three `ODrive v3.6-24V` boards are now flashed with `build/insecta-0.4.8/insecta-0.4.8-unlocked-no-nvm.bin` (`185,856` bytes, 1-byte serial-lock bypass `12 d0 -> 12 e0`) and unified to identical Track A parameters (`trav_upper_lim = 140000`, `vel_limit = 204800`, `vel_ramp_rate = 460800`, `current_lim = 70 A`, `ov_trip = 25.92 V`, `brake_resistance = 0.47 Ω`; `current_max` is aligned to `75 A` though `0.4.8-dev` enforces `current_lim` at `0x0800f2a0`):

| Board | Serial (hex) | Live `drive_id` | Axis 0 (`M0`) Status | Axis 1 (`M1`) Status |
|---|---|---|---|---|
| **Board 1–2** | `0x0000205135853056` | `120` | Axis 1: `CLOSED_LOOP`, `offset = -1539`, verified in 5-leg Ethernet `P3`/`P2` lift | Axis 2: `CLOSED_LOOP`, `offset = -3674`, verified in 5-leg Ethernet `P3`/`P2` lift |
| **Board 3–4** | `0x0000207c35853056` | `121` *(fixed from `120`)* | Axis 3: `CLOSED_LOOP`, `offset = 3733`, verified in 5-leg Ethernet `P3`/`P2` lift | Axis 4: `CLOSED_LOOP`, `offset = -4014`, verified in 5-leg Ethernet `P3`/`P2` lift |
| **Board 5–6** | `0x0000207835843056` | `122` | Axis 5: `CLOSED_LOOP`, `offset = 4077`, verified in 5-leg Ethernet `P3`/`P2` lift (`pos = 70000`, `Iq = 2.91 A`, `29.9 °C`) | Axis 6: Calibrated Dec 4 (`R = 0.02953 Ω`, `L = 86.28 µH`, `offset = -3638` exact match to 2023 NVM); currently parked `IDLE` (`startup_* = False`, motor plug disconnected) due to external `~0.016 Ω` Phase B–C short proven via Dec 5 `M0 ↔ M1` swap test (`M1` itself proven healthy at `6.75/6.67/6.81 A` on Axis 5) |
