# Electronics Bay, Power Supply & Wiring Architecture

- **Primary Evidence:**
  - `photos/05-central-electronics-bay-2023.jpg` & `photos/06-toroidal-psu-and-bridge-2023.jpg`
  - `photos/07-rig-overview-teardown-2026.jpg` through `photos/11-board56-transformer-buck-diodes-2026.jpg` (Dec 2, 2026 counterclockwise electronics bay audit — all 3 ODrive boards, wiring, transformer label)
  - `reference/actuator-calibration-2021-07.pdf`

---

## Visual Inspection of Central Electronics Bay (Updated Dec 2, 2026 Audit)

### 1. Power Supply (Custom Unregulated Linear Toroidal PSU)
- **Massive central toroidal transformer** manufactured by **`Swift Heat & Control`** (`info@swiftheat.com`, Johannesburg, South Africa; label dated **`14/07/21`** — July 14, 2021; visible in `photos/11-board56-transformer-buck-diodes-2026.jpg`).
- **AC Inlet & Soft-Start:** IEC C14 AC inlet + rocker switch at the end of the `Axis 1–2` arm. On top of Board 1–2 (`photos/08-board12-odrive-softstart-2026.jpg`), an **`ATE RB50 8R2 J`** (`8.2 Ω`, 50 W) aluminum power resistor is stacked above the brake resistor alongside a **`0.47 µF 305 V~` X2 safety capacitor** — providing AC inrush / soft-start limiting for the big toroidal transformer.
- **Rectifier / Bulk Capacitor Banks:** Custom FR4 PCBs flanking the transformer, each packed with dozens of **`1000 µF 35 V` 105 °C** electrolytic capacitors in parallel to absorb regenerative braking spikes from the 6 actuators *(note: disassembly `0x0800e2ec` proved `AXIS_ERROR_DC_BUS_OVER_VOLTAGE` is unreachable dead code in `0.4.8-dev`, so keeping the `0.47 Ω` brake resistors connected and `ov_trip = 25.92 V` active-clamp margin enabled is essential!)*.
- **Diode Protection Bus Under Each ODrive:** Axial diodes soldered across a bus bar on the CNC aluminum mounting plate directly beneath each ODrive (`photos/09-board34-odrive-blue-wires-2026.jpg`, `photos/11-board56-transformer-buck-diodes-2026.jpg`) — this is the unusual power-input modification PeterW noticed.
- **Auxiliary DC-DC Buck Converter:** A small blue buck converter PCB (`IN-` visible in `photos/11-board56-transformer-buck-diodes-2026.jpg`) sits on the chassis floor directly in front of Board 5–6 to step 24V down for low-voltage logic/comms/LEDs.

### 2. Three Motor Controllers — ALL THREE Confirmed `24V ODRIVE V3.6`
Every board is visually confirmed **`24V ODRIVE`** with a gold **`50W 0.5ΩJ`** (`0.5 Ω ±5%`, 50 W) brake resistor on `AUX`, yellow **Amass MT60** 3-pin motor connectors (external), and **4-core shielded audio cable (`SOUND STREAM`)** encoder harnesses (4 inner wires + bare copper drain shield soldered to `GND` on the 5-pin `M0`/`M1` encoder headers):

| ODrive Board | Base Arm | Motor Phase Wire Color (Internal) | Cable Labels Seen | Special Notes (Dec 2, 2026 Audit) |
|---|---|---|---|---|
| **Board 1–2** (`drive_id = 120`, unified Dec 2, 2026) | Rear / AC Power Socket arm (`photos/08-board12-odrive-softstart-2026.jpg`) | **Yellow/Green** twisted | Yellow sleeve `2` | Flashed Track A unlocked `0.4.8-dev` (serial `0x0000205135853056`); Axes 1–2 verified in 5-leg Ethernet `P3`/`P2` lift; has stacked `ATE RB50 8R2 J` AC soft-start resistor + `0.47 µF 305V~` X2 cap |
| **Board 3–4** (`drive_id = 121`, unified Dec 2, 2026) | Front-Right arm (`photos/09-board34-odrive-blue-wires-2026.jpg`) | **Blue** twisted | — | Fixed `drive_id` from `120` to `121`; flashed Track A unlocked `0.4.8-dev`; exposed bare-copper UART splice above `GPIO1/GPIO2` needs insulation |
| **Board 5–6** (`drive_id = 122`, unified Dec 3, 2026) | Front-Left arm (`photos/10-board56-odrive-brown-wires-2026.jpg`, `photos/11-board56-transformer-buck-diodes-2026.jpg`) | **Brown** twisted | Yellow sleeve `5`, Sharpie `6` | Flashed Track A unlocked `0.4.8-dev` (serial `0x0000207835843056`); `M0` & `M1` proven 100% healthy via Dec 5 plug-swap test (`6.75/6.67/6.81 A` on `M1`); Axis 5 live on Ethernet, Axis 6 parked `IDLE` (yellow Amass `MT60` motor plug disconnected due to `10.5 mΩ` loop / `~2.5–4.5 mΩ` external Phase B–C short; missing Y-divider cap & paper-thin bare solder cups found Dec 22, 2026); blue buck PCB visible in front of board |

### 3. Confirmed Ethernet Bridge (`USR-TCP232-T2`) & Shared Daisy-Chained UART4 Bus (PROVEN!)
- **Confirmed Bridge PCB (Dec 5, 2026 visual inspection):** Close-up photos inside the central bay confirmed the green Ethernet bridge PCB silkscreen is **`USR-TCP232-T2`** — a **100% transparent Ethernet-to-UART module** with **zero microcontroller translator**.
- **Wire consequence:** Raw UDP packets sent to `255.255.255.255:20108` are forwarded byte-for-byte onto the shared **`460,800`-baud `UART4`** bus. That means the host (Mission Control, `tools/udp_rig_test.py`, or FlyPT Mover) MUST send native ODrive `0.4.8-dev` ASCII lines (`G 0 100 ...`, `P3`/`P2`/`P0`, and 6-line `A 1 <u1>\r...A 6 <u6>\r`), NOT `DragonFly.Mover`'s 14-arg `A <a1..a6> ...` line (which `sscanf("A %u %f")` silently drops).
- **Daisy-chained UART4 wiring:** Close-ups of ALL THREE boards (`photos/08..11*.jpg`) show a 3-pin white JST plug on `GPIO1`/`GPIO2` (`UART4 TX/RX`) with **two white/grey wires spliced together at each connector**, daisy-chaining all three ODrives onto that single `USR-TCP232-T2` UART bus.
- **Consequence:** Because all 3 ODrives hear the exact same UART stream (`A 1..A 6`, `P 3`, `P 2`, `G ...`), each board **MUST** have its own unique `drive_id` (`120` for Board 1–2, `121` for Board 3–4, `122` for Board 5–6). Board 3–4 previously having `drive_id = 120` caused Axes 3 & 4 to mirror Axes 1 & 2!

> **SAFETY WARNING — EXPOSED BARE COPPER SPLICES (INCLUDING NEXT TO AC MAINS):**
> 1. **CRITICAL — `USR-TCP232-T2` JST plug (Dec 5, 2026 photo):** An exposed bare-copper twisted UART4 splice sits directly on the `USR-TCP232-T2` JST plug, millimeters from uninsulated AC mains spade lugs. Insulate immediately with heat-shrink or electrical tape while AC power is disconnected!
> 2. **Boards 3–4 & 5–6 (`photos/09-board34-odrive-blue-wires-2026.jpg`, `photos/11-board56-transformer-buck-diodes-2026.jpg`):** Twisted UART wire splices above `GPIO1/GPIO2` and bare copper encoder shield braids at the `M0`/`M1` JST plugs hover millimeters above exposed PCB traces and 24V pads. Wrap cleanly with Kapton tape or heat-shrink tubing before closing the housing!
> 3. **Missing Amass `MT60` Y-divider rear caps (`photos/18..20-*.jpg`, Dec 22, 2026):** Opening Axis 6's yellow **Amass `MT60`** 3-pin motor power plug revealed Insecta omitted the snap-on yellow nylon Y-divider rear insulating cap and individual heat-shrink, leaving all 3 bare `36 A` solder cups squeezed to paper-thin clearances under a single black outer heat-shrink sleeve. Inspect all 6 motor `MT60` plugs and fit individual cup insulation plus snap-on yellow Y-divider caps!

---

## Axis-to-ODrive Mapping

From `reference/actuator-calibration-2021-07.pdf`:

| ODrive Board | `drive_id` (Expected) | `M0` (`axis0`) | `M1` (`axis1`) | Base Position (`Base.png`) |
|---|---|---|---|---|
| **Board 1–2** | `120` (`0x78`) | **Axis 1** | **Axis 2** | Rear / Power Socket arm |
| **Board 3–4** | `121` (`0x79`) *(fixed from `120` in Dec 2026 unified config)* | **Axis 3** | **Axis 4** | Front-Right arm |
| **Board 5–6** | `122` (`0x7a`) *(from Sector 11 NVM; STM32 serial `0x0000207835843056`)* | **Axis 5** | **Axis 6** | Front-Left arm |

> **CRITICAL SAFETY RULE (from PeterW's ODrive 3.6 setup guide):**
> Once an axis is calibrated (`pre_calibrated = True`), **NEVER swap the 3 motor phase wires** without re-running full motor+encoder calibration! Swapping phases after saving calibration causes immediate runaway commutation and can destroy the ODrive MOSFETs or overheat the brake resistor within seconds.
