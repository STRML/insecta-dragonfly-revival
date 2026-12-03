# Sam's Rig-Side Checklist: Photos, Measurements & Board Dumps

Take your phone, a tape measure, masking tape + Sharpie, a USB cable, and your ST-Link V2 downstairs to the rig. Knocking out everything on this single sheet gives us 100% of the missing ground truth to safely revive the rig on **either** Track A or Track B.

Drop all new photos into `hardware-audit/photos/` and raw dumps into `odrive/backups/`.

---

## Part 1 — Photo Shot List (Power OFF!)

### A. Overall Rig & Orientation
- [x] **P1 — Full rig wide shot** *(captured `photos/07..13*.jpg`)*
- [x] **P2 — Full rig rear/side shot** *(confirmed Rear/AC inlet = Board 1–2 yellow/green, Front-Right = Board 3–4 blue, Front-Left = Board 5–6 brown)*
- [ ] **P3 — Close-up of actuator mounting labels/numbers** on both the base corners and upper platform corners (confirming which physical corner is `1..6`)

### B. Central Electronics Bay (Cover Removed — Most Important!)
- [x] **P4 — Overhead photos of the open triangular electronics bay** *(captured `photos/07..11*.jpg`)*
- [ ] **P5 — Close-up of the Ethernet-to-UART bridge PCB** (inside the PSU/Ethernet inlet housing) — **front AND back**, sharp enough to read every chip part number (`USR-TCP232-T2`, STM32, ESP32, etc.) and connector label!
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

## Part 4 — Non-Destructive Board Readback & ST-Link Backups

Connect **one board at a time** (24V ON with no motion command sent, OR ST-Link 3.3V with 24V OFF):

### 1. Read live info in `odrivetool` (all 3 boards)
Run these 5 lines in `odrivetool` for each board and paste the output back to me:
```python
print("serial_dec:", odrv0.serial_number, "serial_hex:", hex(odrv0.serial_number))
print("fw:", odrv0.fw_version_major, odrv0.fw_version_minor, odrv0.fw_version_revision, odrv0.fw_version_unreleased)
print("hw:", odrv0.hw_version_major, odrv0.hw_version_minor, odrv0.hw_version_variant)
print("vbus:", odrv0.vbus_voltage)
print("drive_id:", getattr(odrv0.axis0.controller.config, "drive_id", "NONE (stock fw)"))
dump_errors(odrv0)
```

| Board | `serial_hex` | `fw` | `vbus_voltage` (idle) | `drive_id` | Any errors? |
|---|---|---|---|---|---|
| **Board 1–2** | `0x____________` | `________` | `______ V` | `____` | `________` |
| **Board 3–4** | `0x____________` | `________` | `______ V` | `____` | `________` |
| **Board 5–6** | **`0x0000207835843056`** ✅ | **`0.5.6`** *(mainline)* | **`20.968 V`** | `n/a` *(stock 0.5.6)* | `axis0`: `0x0` (closed-loop); `axis1`: `0x1` (detached) |

### 2. Back up all 3 boards' current JSON configs
```sh
mkdir -p odrive/backups
odrivetool backup-config odrive/backups/axis1-2-current.json
odrivetool backup-config odrive/backups/axis3-4-current.json
odrivetool backup-config odrive/backups/axis5-6-current.json
```

### 3. Dump raw 1 MB flash from Boards 1–2 and 3–4 via ST-Link (`st-flash` on Mac!)
```sh
st-info --probe
st-flash read odrive/backups/firmware-axis-12-raw.bin 0x08000000 0x100000
st-flash read odrive/backups/firmware-axis-34-raw.bin 0x08000000 0x100000
```
Then run our auditor to verify everything in one command:
```sh
python3 tools/audit_board_dumps.py \
  odrive/firmware-axis-56.bin \
  odrive/backups/firmware-axis-12-raw.bin \
  odrive/backups/firmware-axis-34-raw.bin
```

---

## Part 5 — Physical Reassembly & Wiring Repair Checklist (Before First Motion!)

Complete every item here before running calibration or sending live motion (`P3`/`P2`/FlyPT) to the rig:

### A. Detached Actuator (Axis 6) — `AS5047P-TS_EK_AB V5.0` Encoder Endcap
*(Reference photo: `photos/14-as5047p-magnetic-encoder-endcap-2026.jpg`)*
- [ ] **Trim & seal frayed braided sleeve:** Cut back the loose black PET braided-sleeve filaments splaying across the `AS5047P-TS_EK_AB` PCB and secure the sleeve end cleanly with heat-shrink or tape behind the zip-tie strain relief.
- [ ] **Inspect, clean & reflow `P2` solder joints:** Clean flux crust around the bottom through-hole pads of header `P2` (`A`, `B`, `I`, `5V`/`3V3`, `GND`) with isopropyl alcohol; inspect closely with a loupe/phone zoom for cold joints, cracked wires, or stray whiskers/bridges, and touch up any suspect joints with fresh solder.
- [ ] **Verify `JP1` / PCB integrity & mounting screws:** Confirm the two socket-head mounting screws sit snug (not crushing any trace) and the PCB sits flat in the red CNC pocket.
- [ ] **Check the diametrically magnetized shaft magnet:** Before bolting the endcap onto the actuator head, confirm the small circular magnet glued to the rear of the motor shaft is still firmly bonded, centered, undamaged, and will sit ~1–2 mm directly over the `AS5047P` IC (`U1`) when closed.
- [ ] **Re-seat red CNC endcap & test encoder counts by hand:** Bolt the endcap back on cleanly, plug in the Axis 6 encoder + motor harness, power up with Axis 6 in `IDLE`, spin the shaft/belt by hand, and verify `odrv0.axis1.encoder.shadow_count` changes smoothly (~`4096` counts per full motor revolution) and `encoder.error == 0` BEFORE running motor/encoder calibration.
- [ ] **Re-mount Axis 6 mechanically** onto the platform/base U-joints only AFTER bench-calibrating Axis 6 horizontally (`plans/03-calibration-and-bringup-checklist.md`).

### B. Central Electronics Bay — Wiring & Safety Cleanup (Power OFF!)
- [ ] **Insulate exposed bare-copper UART4 splices:** Wrap (heat-shrink or quality electrical tape + zip-tie strain relief) the bare-copper twisted white/grey `GPIO1/GPIO2` UART splices hovering directly above the ODrive PCBs on **Board 3–4** (`photos/09-board34-odrive-blue-wires-2026.jpg`) and **Board 5–6** (`photos/10-board56-odrive-brown-wires-2026.jpg`) so vibration can never drop them onto `24V`, `GND`, or MOSFETs.
- [ ] **Double-check motor phase wire order:** Never swap any of the 3 phase wires (`M0-A/B/C` or `M1-A/B/C`) once a board has saved `pre_calibrated = True` — swapping any two phases breaks the saved encoder offset and causes runaway/error on startup.
- [ ] **Verify all brake resistor & DC bus terminals are tight** (`50W 0.5ΩJ` on `AUX`, `DC+`/`DC-` lugs) and no stray fasteners sit near the AC soft-start resistor (`ATE RB50 8R2 J`) / `0.47µF` X2 cap on Board 1–2.
- [ ] **Reinstall central electronics bay cover** once all 3 boards are flashed, configured, and verified.

---

## Part 6 — Quick Decision After Part 1–5

Bring those remaining measurements, Board 1–2 / 3–4 readbacks, and `audit_board_dumps.py` output back here — from that we'll immediately know:
1. Whether Board 3–4 really has the `drive_id = 120` collision bug and what IP/config the PSU Ethernet bridge is using.
2. Whether **Track A** (`build/insecta-0.4.8/insecta-0.4.8-board56-serial-no-nvm.bin` or `insecta-0.4.8-unlocked-no-nvm.bin`, already built & verified!) gets all 6 axes lifting on `P3`/`P2` in one afternoon.
3. Exact dimensions & soft limits to plug into **Track B** (`build/odrive-0.5.6-24v/ODriveFirmware_v3.6-24V-0.5.6-dragonfly.bin`) whenever you're ready to go 100% open-source.
