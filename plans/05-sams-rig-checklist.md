# Sam's Rig-Side Checklist: Photos, Measurements & Board Dumps

Take your phone, a tape measure, masking tape + Sharpie, a USB cable, and your ST-Link V2 downstairs to the rig. Knocking out everything on this single sheet gives us 100% of the missing ground truth to safely revive the rig on **either** Track A or Track B.

Strip EXIF/GPS before adding any public photos into `photos/` (`magick <src> -auto-orient -resize 1600x1600\> -strip -quality 84 photos/<dst>.jpg`), and keep raw dumps local in `odrive/backups/`.

---

## Part 1 — Photo Shot List (Power OFF!)

### A. Overall Rig & Orientation
- [x] **P1 — Full rig wide shot** *(captured `photos/07..13*.jpg`)*
- [x] **P2 — Full rig rear/side shot** *(confirmed Rear/AC inlet = Board 1–2 yellow/green, Front-Right = Board 3–4 blue, Front-Left = Board 5–6 brown)*
- [ ] **P3 — Close-up of actuator mounting labels/numbers** on both the base corners and upper platform corners (confirming which physical corner is `1..6`)

### B. Central Electronics Bay (Cover Removed — Most Important!)
- [x] **P4 — Overhead photos of the open triangular electronics bay** *(captured `photos/07..11*.jpg`)*
- [x] **P5 — Close-up of the Ethernet-to-UART bridge PCB** *(confirmed Dec 5, 2026: silkscreen **`USR-TCP232-T2`**, 100% transparent Ethernet-to-UART4 module with zero MCU translator; exposed bare-copper twisted UART4 splice spotted right on the `USR-TCP232-T2` JST plug next to uninsulated AC spade lugs!)*
- [ ] **P6 — Close-up of the Ethernet/PC inlet port** on the exterior/interior of the PSU chassis (showing what cable/board it plugs into)
- [x] **P7 — Close-up of EACH of the 3 ODrive boards** *(all 3 confirmed `24V ODRIVE V3.6`, `50W 0.5ΩJ` brake resistors, shared daisy-chained white/grey `GPIO1/GPIO2` UART4 bus)*
- [x] **P8 — Close-up of the toroidal transformer & rectifier/capacitor banks** *(Swift Heat & Control toroidal transformer dated `14/07/21`, `1000µF 35V` cap banks, `ATE RB50 8R2 J` soft-start resistor + `0.47µF` X2 cap on Board 1–2, blue buck converter in front of Board 5–6)*
- [ ] **P9 — Close-up of the AC power switch / E-stop / fuse / voltage selector** on the housing

### C. Actuators & Connectors
- [x] **P10 — Close-up of actuator motor head, belt drive, ballscrew & encoder endcap** *(confirmed offset belt-drive head, 15 mm pitch ballscrew, zero physical endstops, genuine ams `AS5047P-TS_EK_AB V5.0` magnetic encoder in red CNC endcap — `photos/14-as5047p-magnetic-encoder-endcap-2026.jpg`)*

---

## Part 2 — Physical Labeling (Power OFF, Before Unplugging Anything)

- [ ] Put masking tape labels on the chassis next to all 3 ODrive boards: **`BOARD 1-2`**, **`BOARD 3-4`**, **`BOARD 5-6`**
- [ ] Label every actuator bulkhead connector `Axis 1` through `Axis 6`
- [ ] If disconnecting motor phase wires from any ODrive terminal block, label all 3 wires **`M0-A / M0-B / M0-C`** (and `M1-A / M1-B / M1-C`) so they can **NEVER** be swapped later

---

## Part 3 — Physical Measurements (Tape Measure, in `mm`)

Record right here (needed to replace PeterW's wrong `1500/105/1150` placeholder dimensions in FlyPT Mover!):

| Measurement | How to Measure | `DragonFly.Mover` Value | **Your Measured Value (mm)** |
|---|---|---|---|
| **`L1`** | Base lower U-joint center-to-center (LONG span between adjacent arms) | `1030 mm` | `________ mm` |
| **`L2`** | Base lower U-joint center-to-center (SHORT span on same arm, e.g., Axis 1 ↔ Axis 2) | `125 mm` | `________ mm` |
| **`L3`** | Platform upper U-joint center-to-center (SHORT span on same mount, e.g., Axis 4 ↔ Axis 5) | `125 mm` | `________ mm` |
| **`L4`** | Platform upper U-joint center-to-center (LONG span between adjacent mounts) | `1030 mm` | `________ mm` |
| **`L_min`** | Actuator eye-to-eye length when **fully retracted** | *(unknown)* | `________ mm` |
| **`L_max`** | Actuator eye-to-eye length when **fully extended** *(measure once 1 actuator is detached!)* | *(unknown)* | `________ mm` |
| **Stroke** | `L_max - L_min` *(compare against 512.7 mm = 140k counts vs. 600 mm)* | `~512–600 mm` | `________ mm` |
| **`Middle`** | `(L_min + L_max) / 2` | `1025 mm` | `________ mm` |

---

## Part 4 — Non-Destructive Board Readback *(Completed Dec 2–3, 2026)*

All three boards were probed live over USB (found on mainline `0.5.6`), flashed to Track A unlocked `0.4.8-dev` over USB DFU (`dfu-util`), and unified via `tools/track_a_configure.py` (`~/.cache/insecta/odrive04-venv`):

| Board | `serial_hex` | `fw` | `vbus_voltage` (idle) | `drive_id` | Status (Dec 5, 2026) |
|---|---|---|---|---|---|
| **Board 1–2** | **`0x0000205135853056`** ✅ | **`0.4.8-dev`** *(unlocked)* | **`21.447 V`** | **`120`** | `axis0/axis1`: `0x0` (verified in 5-leg Ethernet `P3`/`P2` lift) |
| **Board 3–4** | **`0x0000207c35853056`** ✅ | **`0.4.8-dev`** *(unlocked)* | **`21.323 V`** | **`121`** *(fixed from `120`)* | `axis0/axis1`: `0x0` (verified in 5-leg Ethernet `P3`/`P2` lift) |
| **Board 5–6** | **`0x0000207835843056`** ✅ | **`0.4.8-dev`** *(unlocked)* | **`21.216 V`** | **`122`** | `axis0`: `0x0` (live on Ethernet); `axis1`: calibrated `-3638`, parked `IDLE` (motor plug unplugged due to external `~0.016 Ω` Phase B–C short) |

*(Note: All 3 boards were already running mainline `0.5.6` prior to Dec 2, so `odrive/firmware-axis-56.bin` is the sole surviving original `0.4.8-dev` dump; no `st-flash` readback of Boards 1–2 / 3–4 is needed.)*

---

## Part 5 — Physical Reassembly & Wiring Repair Checklist (Before First Motion!)

Complete every item here before running calibration or sending live motion (`P3`/`P2`/FlyPT) to the rig:

### A. Detached Actuator (Axis 6) — `AS5047P-TS_EK_AB V5.0` Encoder Endcap
*(Reference photo: `photos/14-as5047p-magnetic-encoder-endcap-2026.jpg`)*
- [ ] **Trim & seal frayed braided sleeve:** Cut back the loose black PET braided-sleeve filaments splaying across the `AS5047P-TS_EK_AB` PCB and secure the sleeve end cleanly with heat-shrink or tape behind the zip-tie strain relief.
- [ ] **Inspect, clean & reflow `P2` solder joints:** Clean flux crust around the bottom through-hole pads of header `P2` (`A`, `B`, `I`, `5V`/`3V3`, `GND`) with isopropyl alcohol; inspect closely with a loupe/phone zoom for cold joints, cracked wires, or stray whiskers/bridges, and touch up any suspect joints with fresh solder.
- [ ] **Verify `JP1` / PCB integrity & mounting screws:** Confirm the two socket-head mounting screws sit snug (not crushing any trace) and the PCB sits flat in the red CNC pocket.
- [ ] **Check the diametrically magnetized shaft magnet:** Before bolting the endcap onto the actuator head, confirm the small circular magnet glued to the rear of the motor shaft is still firmly bonded, centered, undamaged, and will sit ~1–2 mm directly over the `AS5047P` IC (`U1`) when closed.
- [x] **Re-seat red CNC endcap & bench-calibrate Axis 6:** Completed Dec 4, 2026 (`14.3 s`, `0x0` errors, `R = 0.02953 Ω`, `L = 86.28 µH`, `offset = -3638` exact match to 2023 NVM).
- [ ] **Locate & fix Axis 6's Phase B–C short (power OFF!):** Proven on Axis 6's external path via Dec 5 `M0 ↔ M1` swap (`M1` is 100% healthy; `10.5 mΩ` differential loop leaves `~2.5–4.5 mΩ` external). Dec 22 teardown (`photos/15..20`) found Axis 6's yellow **Amass `MT60`** plug missing its snap-on Y-divider rear cap with 3 bare solder cups squeezed to paper-thin clearances, plus heavy moisture/rust inside the EPS motor (all 3 tabs isolated from case, bearing smooth). Run the binary cable-vs-stator check, clean loose rust/crust (no steel wool), insulate the 3 bare motor tabs, rebuild Axis 6's `MT60` with a Y-divider cap + individual heat-shrink (audit the other 5 `MT60` plugs too), re-verify balanced `Ia / Ib / Ic` at `10 A` on `M1`, then re-enable `axis1` startup flags.
- [ ] **Re-mount Axis 6 mechanically** onto the platform/base U-joints only AFTER the Phase B–C short is cleared and verified balanced at `10 A`.

### B. Central Electronics Bay — Wiring & Safety Cleanup (Power OFF!)
- [ ] **CRITICAL — Insulate exposed bare-copper UART4 splices (including next to AC mains!):** Wrap (heat-shrink or quality electrical tape + zip-tie strain relief) the bare-copper twisted white/grey `GPIO1/GPIO2` UART splices on the **`USR-TCP232-T2` JST plug (millimeters from uninsulated AC spade lugs!)**, **Board 3–4** (`photos/09-board34-odrive-blue-wires-2026.jpg`), and **Board 5–6** (`photos/10-board56-odrive-brown-wires-2026.jpg`) so vibration can never drop them onto AC mains, `24V`, `GND`, or MOSFETs.
- [ ] **Double-check motor phase wire order:** Never swap any of the 3 phase wires (`M0-A/B/C` or `M1-A/B/C`) once a board has saved `pre_calibrated = True` — swapping any two phases breaks the saved encoder offset and causes runaway/error on startup.
- [ ] **Verify all brake resistor & DC bus terminals are tight** (`50W 0.5ΩJ` on `AUX`, `DC+`/`DC-` lugs) and no stray fasteners sit near the AC soft-start resistor (`ATE RB50 8R2 J`) / `0.47µF` X2 cap on Board 1–2.
- [ ] **Reinstall central electronics bay cover** once all 3 boards are flashed, configured, and verified.

---

## Part 6 — Current Status & Next Actions (Dec 5, 2026)

1. **Completed:** All 3 boards flashed to Track A unlocked `0.4.8-dev` (`drive_id = 120 / 121 / 122`), `USR-TCP232-T2` transparent bridge confirmed, Board 5–6 `M0` & `M1` proven healthy, and **Axes 1–5 verified lifting/parking together on Ethernet (`en6`)** (`pos = 70000` -> `pos = 41`).
2. **Next physical work (Power OFF!):** Finish isolating/repairing Axis 6's Phase B–C short (rebuild yellow **Amass `MT60`** plug with snap-on Y-divider cap + individual heat-shrink, check the other 5 `MT60` plugs, clean motor rust/crust without steel wool & insulate bare motor tabs) and insulate all exposed bare-copper UART4 splices (Boards 3–4, 5–6, and `USR-TCP232-T2` JST plug next to AC spade lugs).
3. **Next live verification:** Test native `USR-TCP232-T2` UDP Heave/waves in `gui/server.py`, re-verify Axis 6 `Ia/Ib/Ic` balanced at `10 A`, re-enable Axis 6 startup flags, and run full 6-DOF `P3`/`P2` + `build/profiles/DragonFly-TrackA-Safe.Mover`. *(Track B `build/odrive-0.5.6-24v/ODriveFirmware_v3.6-24V-0.5.6-dragonfly.bin` remains ready whenever you decide to move to 100% open-source `0.5.6` — grab Part 3 tape measurements first!)*
