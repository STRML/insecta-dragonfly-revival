# Actuators, Motors, Encoders & Ballscrews

- **Sources:**
  - `odrive/axis1-2.json`, `odrive/axis3-4.json`, Sector 11 NVM of `odrive/firmware-axis-56.bin`
  - `photos/12-detached-actuator-ballscrew-2026.jpg`, `photos/13-actuator-motor-belt-head-2026.jpg`, `photos/14-as5047p-magnetic-encoder-endcap-2026.jpg`
  - `photos/15-axis6-motor-rotor-corrosion-2026.jpg` through `photos/20-axis6-mt60-plug-6-solder-cups-2026.jpg` (Dec 22, 2026 Axis 6 motor & Amass MT60 plug teardown)
  - `kb/communications/correspondence-technical-summary.md` & `kb/procedures/setup-native-odrive-3.6-peterw.md`

---

## Shipped Hardware Specifications (Verified from ODrive Configs & Dec 2, 2026 Disassembled Actuator Photos)

Photos of the disassembled Axis 5–6 actuator (`photos/07-rig-overview-teardown-2026.jpg`, `photos/12-detached-actuator-ballscrew-2026.jpg`, `photos/13-actuator-motor-belt-head-2026.jpg`, `photos/14-as5047p-magnetic-encoder-endcap-2026.jpg`) reveal the exact internal mechanical architecture:
- **Offset belt-drive head** (`photos/13-actuator-motor-belt-head-2026.jpg`): A repurposed **automotive Electric Power Steering (EPS) 12-slot, 8-pole (`4` pole-pair) inrunner BLDC motor** inside a drawn steel cup wrapped in carbon-fiber vinyl sits parallel alongside the top CNC red U-joint inside a black enclosed belt housing (verified by Dec 22, 2026 teardown `photos/15..17`; note: the belt is completely hidden inside the sleek head, making it look like direct-drive from the outside).
- **Internal linear mechanics** (`photos/12-detached-actuator-ballscrew-2026.jpg`): Precision **15 mm-pitch ballscrew** flanked by **dual stainless linear guide rods** running through a machined aluminum nut/carriage block, terminating in a red bottom cushion/deadstop bumper inside a black outer shroud tube. **Zero physical optical or mechanical endstops** are installed.
- **Magnetic encoder endcap** (`photos/14-as5047p-magnetic-encoder-endcap-2026.jpg`): Verified genuine **ams `AS5047P-TS_EK_AB` (V5.0, `07.01.2015`)** 14-bit magnetic rotary encoder adapter board mounted inside the red CNC aluminum motor endcap. Wired on the `P2` ABI header (`5V`, `GND`, `A`, `B`, `I` → native **4096 CPR** quadrature + Index pulse; `P1` SPI header unused). **Dec 4, 2026 bench result:** After re-seating the red endcap on Axis 6, horizontal calibration completed in `14.3 s` with `0x0` errors, `R = 0.02953 Ω`, `L = 86.28 µH`, and **`encoder.offset = -3638`** (`float = 0.420`) — an exact single-count match to the October 2023 Sector 11 NVM (`-3638`).
- **Axis 6 Phase B–C Short & Dec 22, 2026 Teardown:** An `M0 ↔ M1` 3-pin motor-plug swap test (Dec 5, 2026) proved Board 5–6 (`M0` & `M1`) is 100% healthy (`M1` drove Axis 5 at a balanced `6.75 / 6.67 / 6.81 A`), while Axis 6 carried a solid external Phase B–C short (`Ia = 9.51 A`, `Ib = 31.49 A`, `Ic = 32.43 A` — `3.4×` when `V_b ≠ V_c`). ODrive `0.4.8-dev`'s `state = 4` calibration (`measure_phase_resistance` @ `0x0800eac8`, `measure_phase_inductance` @ `0x0800ebec`) passes `v_beta = 0.0f` (`V_B == V_C`), making calibration mathematically blind to a B–C short. A linear differential fit across all 4 stalled runs (`5–15 A`) yields `V_BC,cmd = 0.192 V + (10.5 mΩ) * I_BC` (`R² = 0.9994`): subtracting ODrive's `6–8 mΩ` on-board series path leaves only `~2.5–4.5 mΩ` external, placing the short at or within `< 25 cm` of the yellow **Amass `MT60`** 3-pin plug (not a "3-pin aviation plug"). At `30–36 A` commanded (`~128–157 A` avg, `~140–185 A` true peak hidden by synchronous midpoint `V0` ADC sampling), high `di/dt` turn-off against the series axial diode bus bar glitches Board 5–6's STM32F405 into `HardFault_Handler()` (`while(1)` with no `IWDG`), producing `ValueError: The device has no langid` until 24V power-cycled. **Dec 22 teardown (`photos/15..20`):** All 3 motor phase tabs are isolated (`OL` / left-aligned `1`) from the bare steel motor case and the rear bearing spins smoothly, though heavy moisture/rust crust sits on the rotor OD and stator bore. Opening Axis 6's yellow **Amass `MT60`** plug revealed Insecta omitted the snap-on yellow nylon Y-divider rear cap and individual heat-shrink, leaving 3 bare oversized solder cups squeezed to paper-thin clearances under a single black outer sleeve.

| Component | Parameter | Verified Value | Evidence Source |
|---|---|---|---|
| **Ballscrew** | Pitch (lead) | **`15.0 mm / rev`** | `controller.config.pitch = 15.0` in all 3 boards |
| **Ballscrew** | Nominal stroke | `600.0 mm` | `controller.config.stroke = 600.0` |
| **Ballscrew** | Firmware-limited usable stroke | **`~512.7 mm`** (all 6 axes unified to `140,000` in Dec 2026; Board 5–6 originally shipped at `177,000` / `~648.2 mm`) | `140,000 / 4096 = 34.18 turns × 15 mm = 512.7 mm` |
| **Motor** | Type | Automotive EPS 12-slot, 8-pole (12N8P) inrunner BLDC (`MOTOR_TYPE_HIGH_CURRENT = 0`), drawn steel cup wrapped in carbon-fiber vinyl | `photos/15..17`, `motor.config.motor_type = 0` |
| **Motor** | Pole pairs | **`4` pole pairs** (8 poles) | `motor.config.pole_pairs = 4` (differs from typical 7-pole-pair DIY motors!) |
| **Motor** | Phase resistance | **`~0.0293 – 0.0328 Ω`** | Measured across all 6 calibrated axes |
| **Motor** | Phase inductance | **`~8.52×10⁻⁵ – 9.17×10⁻⁵ H`** (~85–92 µH) | Measured across all 6 calibrated axes |
| **Motor** | Calibration current | `36.0 A` (`resistance_calib_max_voltage = 5.0 V`) | `motor.config.calibration_current = 36.0` |
| **Motor** | Continuous / Peak current | `40.0 A` cont / `70.0 A` peak (`requested_current_range = 75.0 A`) | `controller.config.current_cont/peak`, `motor.config.current_lim` |
| **Motor** | Max speed (`turns`) | `3000 RPM` (`50 rev/s` → `750 mm/s` linear @ 15 mm pitch) | `controller.config.turns = 3000.0`, `vel_limit = 204,800 counts/s` |
| **Encoder** | Type | **ams `AS5047P`** (`AS5047P-TS_EK_AB` V5.0) magnetic rotary encoder in **ABI incremental + Index (`I`)** mode (`mode = 0`) | Verified silkscreen in `photos/14-as5047p-magnetic-encoder-endcap-2026.jpg`; `encoder.config.mode = 0`, `use_index = true` |
| **Encoder** | Resolution | **`4096 CPR`** (1024 PPR quadrature) | `encoder.config.cpr = 4096` |
| **Encoder** | Bandwidth / Interpolation | `1000 Hz`, phase interpolation enabled | `encoder.config.bandwidth = 1000.0` |
| **Endstops** | Physical limit switches | **None installed** (original firmware uses current-stall bottom deadstop homing: `dead_current = 30A`, `dead_speed = -2000 counts/s`, `dead_lift = 150 counts`) | `min_endstop` / `max_endstop` disabled; `deadstop_calibrate` parameters in 0.4.8 firmware |

---

## Why 15 mm Ballscrew Pitch Matters (PeterW's Warning)

- Most DIY ODrive 6DOF rigs (`PeterW`, `chiarelloa`) use **5 mm or 10 mm pitch** ballscrews (`SFU1610`).
- Sam's **15 mm pitch** gives much higher linear speed (`750 mm/s` at 3000 RPM), **but requires significantly higher holding/lifting torque and motor current** (up to 60–70 A peak), and the actuators **back-drive under gravity** when unpowered ("the platform wants to fall" / actuators retract under platform weight).
- Because of the high pitch and low mechanical advantage, PID tuning (`pos_gain`, `vel_gain`, `vel_integrator_gain`) on stock ODrive firmware is more sensitive — start with conservative `vel_limit` and keep a hand on the E-stop / power switch.

---

## Historical Discrepancy: June 2020 Planned Design vs. Delivered Hardware

In a June 2020 progress update (summarized in `kb/communications/correspondence-technical-summary.md`), Insecta Tech described an ambitious next-gen custom actuator:
- Texas Instruments motor-control MCU (C2000-class with Fast Current Loop & CLB) + TI GaNFETs @ 50 kHz PWM + LC sine filter
- iC-Haus 22.7-bit (~7M CPR) reflective optical encoder engraved into a hollow motor shaft
- 20 mm-pitch ballscrew (800 mm/s), 900 W PFC PSU, 220V/110V step-up transformer, plus an included Android configuration tablet

**None of that custom TI/GaNFET/iC-Haus hardware shipped in Sam's Dragonfly.** Instead, the delivered unit used Insecta's proven ODrive v3.6 24V + 4096 CPR encoder + 15 mm-pitch ballscrew + toroidal linear PSU architecture.

---

## Replacement & Spares Reference (Motor & Connectors)

### Motor Replacement Specs (If a Stator or Rotor Ever Fails)
- **Architecture:** Automotive Electric Power Steering (EPS) **12-slot, 8-pole (`4` pole-pair) inrunner BLDC**, concentrated windings.
- **Mechanical:** Drawn steel cup (wrapped in carbon-fiber vinyl), **4-bolt scalloped mounting flange** with a rectangular side-exit notch for the phase terminals; potted permanent-magnet cylindrical rotor on a fine-splined steel shaft (splines on both sides of the rotor) with a rear ball bearing and a diametrically magnetized sensor magnet on the rear shaft tip (for the `AS5047P` encoder).
- **Electrical / Terminals:** Molded black plastic 3-ring busbar crown with 12 vertical copper U-crimp hooks and **3 bare radial flat phase tabs** (factory diamond emboss mark on middle tab); `R_p_true ≈ 26.7 mΩ` (`R_meas = 0.0293–0.0328 Ω`), `L_p = 85.2–91.7 µH`, `12V/24V` high-current class (`40 A` cont / `70 A` peak on ODrive).
- **Motor phase tab wire order** (`photos/17-axis6-motor-phase-tabs-2026.jpg`, facing the 3 flat tabs): **Left = Brown**, **Middle = Yellow/Green**, **Right = Blue**. Insulate bare tabs and the steel housing notch lip with Kapton/electrical tape before reassembly.
- **OEM part number status:** Standard Tier-1 automotive EPS family (e.g. JTEKT, Bosch, ZF, Mando, NSK, Mitsuba, Nidec). Exact vehicle/OEM part number has not yet been read — check the bottom of the steel can or peel back the carbon-fiber vinyl if sourcing a direct drop-in replacement.
- **Cleaning warning:** Never use steel wool near the permanent-magnet rotor (iron fibers stick permanently); use IPA + nylon brush on the stator bore and painter's tape/putty to lift magnetic grit off the rotor.

### Motor Power Connector Replacement Specs
- **Connector:** Genuine **Amass `MT60`** (3.5 mm 3-pin bullet connector, male/female pairs **with snap-on yellow nylon Y-divider rear insulating caps**, ~$8 for a 5-pair pack). *(Note: the silver threaded 5-pin connectors above them are `GX16` encoder plugs.)*
- **Axis 6 `MT60` pinout** (`photos/20-axis6-mt60-plug-6-solder-cups-2026.jpg`, with `Amass` + Sharpie `6` facing up): **Top (`+`) = Blue**, **Middle = Yellow/Green**, **Bottom (`-`) = Brown**.
- **Assembly notes:** Plug into a spare mating half as a soldering alignment jig/heatsink, thread the yellow Y-divider cap (plus optional individual 4–5 mm heat-shrink on each cup) onto the 3 wires *before* soldering, and never swap phase order on a calibrated axis. Audit the other 5 `MT60` plugs too, as Insecta likely omitted the Y-divider caps on all 6.
