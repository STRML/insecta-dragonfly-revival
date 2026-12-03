# Phase 0: Hardware Audit, Complete Backups & Bench Preparation

**Goal:** Gather every missing ground-truth fact from the physical rig and create complete, immutable backups of all three ODrive boards **before flashing or changing a single byte**.

**Estimated time:** 1–2 hours (power off for physical inspection; 24V power on only for read-only USB/ST-Link dumps).

---

## Step 0.1 — Physical & Visual Audit of the Electronics Bay (Power OFF)

Open the central triangular PSU housing (as in `photos/05-central-electronics-bay-2023.jpg`) and document with clear, well-lit close-up photos (save into a new `hardware-audit/` folder):

1. **Identify all three ODrive boards physically** and stick physical labels on their chassis mounts:
   - `Board 1-2` (Rear / Power Socket arm: `M0` = Axis 1, `M1` = Axis 2)
   - `Board 3-4` (Front-Right arm: `M0` = Axis 3, `M1` = Axis 4)
   - `Board 5-6` (Front-Left arm: `M0` = Axis 5, `M1` = Axis 6)
2. **Confirm silkscreen revision & voltage on ALL THREE boards:**
   - Verify all three say `24V ODRIVE V3.6` (we already confirmed one in `photos/06-toroidal-psu-and-bridge-2023.jpg`).
3. **Photograph & trace the mystery green comms/bridge PCB** (partially visible behind the brake resistor in `photos/06-toroidal-psu-and-bridge-2023.jpg`):
   - Read every IC marking (e.g., `USR-TCP232-T2`, STM32, ESP32, W5500, MAX485, etc.).
   - Trace the grey/white JST UART wires from the bridge PCB to each of the 3 ODrive boards' `GPIO1/GPIO2` (`UART4`) headers:
     - Are all 3 ODrives wired to a **single shared TX bus** (star/daisy-chain), OR does the bridge have **3 independent UART channels**?
     - *Why this matters:* If all 3 ODrives share one TX bus, `drive_id` **must** be unique (`120`, `121`, `122`) so Board 3–4 stops mirroring Board 1–2. If there are 3 independent UARTs, confirm whether the bridge still sends `A 1..6` or per-board `A 1..2`.
4. **Inspect the toroidal PSU & rectifier banks:**
   - Check for bulging/leaking capacitors on the two side capacitor banks, loose screw terminals, or heat discoloration on the 3 gold `50W` brake resistors.
   - Check how AC power switches on (single main breaker/E-stop? soft-start relay?).
5. **Label every motor phase cable & encoder cable** before loosening any connector:
   - Mark each actuator's 3 phase leads (`A/B/C` or `1/2/3`) and bulk-head socket (`Axis 1`..`Axis 6`) with permanent tape/heat-shrink.

---

## Step 0.2 — Non-Destructive Readback of All Three ODrive Boards

Connect one board at a time via USB (and ST-Link V2 on the `J2` SWD header: `SWDIO`, `SWCLK`, `GND`, `3.3V` — note: do NOT fight the board's 3.3V regulator if powered by 24V; connect `SWDIO`, `SWCLK`, `GND` only when 24V-powered, or power logic via 3.3V ST-Link with 24V OFF).

Record the following table for all three boards:

| Board | Physical Axes | `odrv0.serial_number` (dec & hex) | Current `fw_version` (`major.minor.rev.unrel`) | Current `drive_id` | Status |
|---|---|---|---|---|---|
| Board 1–2 | Axis 1 & 2 | *(record)* | *(expect `0.4.8.1`)* | *(was `120`)* | *(record)* |
| Board 3–4 | Axis 3 & 4 | *(record)* | *(expect `0.4.8.1`)* | *(was `120`!)* | *(record)* |
| Board 5–6 | Axis 5 & 6 | **`0x0000207835843056`** *(verify!)* | *(currently stock `0.4.x`?)* | *(none if stock)* | *(record)* |

### Capture Missing Backups via ST-Link (`st-flash` on Mac or STM32CubeProgrammer)
We currently only have a 1 MB flash dump of Board 5–6 (`odrive/firmware-axis-56.bin`). **Dump Boards 1–2 and 3–4 right now so every board's original factory firmware and NVM are permanently archived:**

```sh
# Check ST-Link connection (with board powered cleanly)
st-info --probe

# Dump full 1 MB STM32F405 flash (0x08000000, size 0x100000)
st-flash read odrive/backups/firmware-axis-12-raw.bin 0x08000000 0x100000
st-flash read odrive/backups/firmware-axis-34-raw.bin 0x08000000 0x100000
```

> **Verification check:** Once dumped, we can run a 2-second Python diff between `firmware-axis-12-raw.bin`, `firmware-axis-34-raw.bin`, and `firmware-axis-56.bin` (`0x000000`–`0x02d5ff`). **Prediction:** They will be byte-for-byte identical EXCEPT for the 8-byte serial number at `0x0219a0`! Confirming that gives us 100% mathematical certainty that no other board-specific differences exist in Insecta's firmware.

### Capture Current `odrivetool` Configs
```sh
odrivetool backup-config odrive/backups/axis1-2-current.json
odrivetool backup-config odrive/backups/axis3-4-current.json
odrivetool backup-config odrive/backups/axis5-6-current.json
```

Also record `odrv0.vbus_voltage` when the 24V toroidal PSU is energized (no load) so we know the exact resting DC bus voltage (expect `~23.0–24.5 V`, safely below the `25.0–25.92 V` overvoltage trip).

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

- [ ] Close-up photos & chip IDs of the green Ethernet/UART bridge PCB and UART wiring topology saved.
- [ ] All 3 ODrive boards labeled (`1-2`, `3-4`, `5-6`) with `serial_number`, `fw_version`, and resting `vbus_voltage` logged.
- [ ] 1 MB raw flash backups of Boards 1–2 and 3–4 captured and diffed against `firmware-axis-56.bin`.
- [ ] Exact physical `L1`, `L2`, `L3`, `L4`, `L_min`, `L_max`, and usable stroke measured.
- [ ] All 6 motor phase harnesses and encoder plugs clearly labeled.
