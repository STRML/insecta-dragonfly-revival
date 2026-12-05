# Phase 0: Hardware Audit, Complete Backups & Bench Preparation

**Goal:** Gather every missing ground-truth fact from the physical rig and create complete, immutable backups of all three ODrive boards **before flashing or changing a single byte**.

**Estimated time:** 1–2 hours (power off for physical inspection; 24V power on only for read-only USB/ST-Link dumps).

---

## Step 0.1 — Physical & Visual Audit of the Electronics Bay (Power OFF)

Open the central triangular PSU housing (as in `photos/05-central-electronics-bay-2023.jpg`) and document with clear, well-lit close-up photos (EXIF-stripped into `photos/` for public docs):

1. **Identify all three ODrive boards physically** and stick physical labels on their chassis mounts:
   - `Board 1-2` (Rear / Power Socket arm: `M0` = Axis 1, `M1` = Axis 2)
   - `Board 3-4` (Front-Right arm: `M0` = Axis 3, `M1` = Axis 4)
   - `Board 5-6` (Front-Left arm: `M0` = Axis 5, `M1` = Axis 6)
2. **Confirm silkscreen revision & voltage on ALL THREE boards:**
   - Verify all three say `24V ODRIVE V3.6` (we already confirmed one in `photos/06-toroidal-psu-and-bridge-2023.jpg`).
3. **Photograph & trace the green comms/bridge PCB** (confirmed Dec 5, 2026 to be a **100% transparent `USR-TCP232-T2`** Ethernet-to-UART4 module with zero MCU translator; partially visible behind the brake resistor in `photos/06-toroidal-psu-and-bridge-2023.jpg`):
   - Confirmed silkscreen `USR-TCP232-T2` forwarding UDP `20108` raw to `UART4` @ `460,800` baud.
   - Confirmed all 3 ODrives share a **single daisy-chained TX/RX bus** (`GPIO1/GPIO2` JST splices), so `drive_id` **must** be unique (`120`, `121`, `122`) and UDP commands must use native `G 0 100 ...` + `A 1..6` framing.
   - **Safety catch:** Exposed bare-copper twisted UART4 splices exist on Boards 3–4, Board 5–6, and directly on the `USR-TCP232-T2` JST plug (millimeters from uninsulated AC spade lugs) — insulate with heat-shrink/tape while AC power is OFF!
4. **Inspect the toroidal PSU & rectifier banks:**
   - Check for bulging/leaking capacitors on the two side capacitor banks, loose screw terminals, or heat discoloration on the 3 gold `50W` brake resistors.
   - Check how AC power switches on (single main breaker/E-stop? soft-start relay?).
5. **Label every motor phase cable & encoder cable** before loosening any connector:
   - Mark each actuator's 3 phase leads (`A/B/C` or `1/2/3`) and bulk-head socket (`Axis 1`..`Axis 6`) with permanent tape/heat-shrink.

---

## Step 0.2 — Non-Destructive Readback of All Three ODrive Boards *(Completed Dec 2–3, 2026)*

Completed live over USB (`tools/probe_odrive.py`, logged in `DEVICE_LOG.md`). All three boards turned out to be running mainline `0.5.6` from earlier recovery attempts (making the Oct 2023 ST-Link dump `odrive/firmware-axis-56.bin` the sole surviving copy of Insecta `0.4.8-dev`), and all three were subsequently flashed to Track A unlocked `0.4.8-dev` via USB DFU (`dfu-util`) with unified configs:

| Board | Physical Axes | `odrv0.serial_number` (hex / dec) | Live `fw_version` | Live `drive_id` | Resting `vbus_voltage` & Status |
|---|---|---|---|---|---|
| Board 1–2 | Axis 1 & 2 | `0x0000205135853056` (`35533162360918`) | `0.4.8.1` *(unlocked)* | `120` | `21.447 V` — Axes 1–2 verified in 5-leg Ethernet `P3`/`P2` lift |
| Board 3–4 | Axis 3 & 4 | `0x0000207c35853056` (`35717845954646`) | `0.4.8.1` *(unlocked)* | `121` *(fixed from `120`)* | `21.323 V` — Axes 3–4 verified in 5-leg Ethernet `P3`/`P2` lift |
| Board 5–6 | Axis 5 & 6 | `0x0000207835843056` (`35700666019926`) | `0.4.8.1` *(unlocked)* | `122` | `21.216 V` — Axis 5 live on Ethernet; Axis 6 calibrated (`-3638`), parked `IDLE` pending external `~0.016 Ω` Phase B–C short repair |

*(Measured idle DC bus voltage across all 3 boards on the 24V toroidal PSU is `20.4–21.4 V`, safely below the `25.92 V` overvoltage trip setting. For future boards still running stock Insecta `0.4.8-dev`, dump 1 MB flash via `st-flash read <out.bin> 0x08000000 0x100000` and compare with `tools/audit_board_dumps.py`.)*

---

## Step 0.3 — Measure Exact Physical Rig Dimensions & Actuator Stroke

Needed for both Track A verification and Track B (PeterW FlyPT 3.6.0 Beta native-ODrive profile, which currently holds PeterW's wrong placeholder dimensions `1500/105/1150`):

1. **Base joint distances (center-to-center of lower U-joints):**
   - `L1` = long span between adjacent pairs (check against `DragonFly.Mover`'s `1030 mm`)
   - `L2` = short span between paired joints on the same arm (check against `125 mm`)
2. **Platform joint distances (center-to-center of upper U-joints):**
   - `L3` = short span between paired upper joints (check against `125 mm`)
   - `L4` = long span between adjacent upper pairs (check against `1030 mm`)
3. **Actuator lengths (eye-to-eye / U-joint center to U-joint center):**
   - `L_min` (fully retracted hard stop)
   - `L_max` (fully extended hard stop, measured safely by hand on a disconnected actuator)
   - `Actual physical stroke` = `L_max - L_min` (compare against `512.7 mm` = `140,000 counts` vs. `600 mm` nominal vs. `648.2 mm` = `177,000 counts`!)
   - `Middle` = `(L_min + L_max) / 2` (check against `1025 mm`)
4. **Verify ballscrew pitch physically (optional sanity check):**
   - Rotate one disconnected motor shaft exactly 1 revolution (or 10 revolutions) and confirm `15 mm` (or `150 mm`) linear travel.

---

## Step 0.4 — Safe Mechanical Support Before Disconnecting Actuators

- Build/place **solid wooden cribbing or heavy-duty jack stands/sawhorses** under the upper cockpit platform so it rests completely supported with zero weight on the actuators.
- Have a **second person** steady the platform when unbolting any actuator clevis/U-joint.
- Set up a clean horizontal bench/floor cradle next to the rig where one actuator at a time can lie flat and extend/retract freely by at least ±20 cm without snagging cables.

---

## Exit Criteria for Phase 0

- [x] Close-up photos & chip IDs of the green Ethernet/UART bridge PCB (`USR-TCP232-T2` transparent bridge) and daisy-chained UART4 wiring topology confirmed.
- [x] All 3 ODrive boards identified (`1-2`, `3-4`, `5-6`) with `serial_number`, `fw_version`, and resting `vbus_voltage` (`20.4–21.4 V`) logged in `DEVICE_LOG.md`.
- [x] Firmware baseline audited (all 3 boards were on mainline `0.5.6`; `odrive/firmware-axis-56.bin` confirmed the sole surviving `0.4.8-dev` image, subsequently flashed & verified on all 3 boards).
- [ ] Exact physical `L1`, `L2`, `L3`, `L4`, `L_min`, `L_max`, and usable stroke measured.
- [ ] All 6 motor phase harnesses and encoder plugs clearly labeled.
