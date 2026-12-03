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
- **Rectifier / Bulk Capacitor Banks:** Custom FR4 PCBs flanking the transformer, each packed with dozens of **`1000 µF 35 V` 105 °C** electrolytic capacitors in parallel to absorb regenerative braking spikes from the 6 actuators without tripping overvoltage (`25.0–25.92 V`).
- **Diode Protection Bus Under Each ODrive:** Axial diodes soldered across a bus bar on the CNC aluminum mounting plate directly beneath each ODrive (`photos/09-board34-odrive-blue-wires-2026.jpg`, `photos/11-board56-transformer-buck-diodes-2026.jpg`) — this is the unusual power-input modification PeterW noticed.
- **Auxiliary DC-DC Buck Converter:** A small blue buck converter PCB (`IN-` visible in `photos/11-board56-transformer-buck-diodes-2026.jpg`) sits on the chassis floor directly in front of Board 5–6 to step 24V down for low-voltage logic/comms/LEDs.

### 2. Three Motor Controllers — ALL THREE Confirmed `24V ODRIVE V3.6`
Every board is visually confirmed **`24V ODRIVE`** with a gold **`50W 0.5ΩJ`** (`0.5 Ω ±5%`, 50 W) brake resistor on `AUX`, yellow **Amass MT60** 3-pin motor connectors (external), and **4-core shielded audio cable (`SOUND STREAM`)** encoder harnesses (4 inner wires + bare copper drain shield soldered to `GND` on the 5-pin `M0`/`M1` encoder headers):

| ODrive Board | Base Arm | Motor Phase Wire Color (Internal) | Cable Labels Seen | Special Notes (Dec 2, 2026 Audit) |
|---|---|---|---|---|
| **Board 1–2** (`drive_id = 120`) | Rear / AC Power Socket arm (`photos/08-board12-odrive-softstart-2026.jpg`) | **Yellow/Green** twisted | Yellow sleeve `2` | Has stacked `ATE RB50 8R2 J` AC soft-start resistor + `0.47 µF 305V~` X2 cap |
| **Board 3–4** (`drive_id = 121` — *fix from `120`!*) | Front-Right arm (`photos/09-board34-odrive-blue-wires-2026.jpg`) | **Blue** twisted | — | Has exposed bare-copper UART splice above `GPIO1/GPIO2` — **insulate with heat-shrink/Kapton!** |
| **Board 5–6** (`drive_id = 122`) | Front-Left arm (`photos/10-board56-odrive-brown-wires-2026.jpg`, `photos/11-board56-transformer-buck-diodes-2026.jpg`) | **Brown** twisted | Yellow sleeve `5`, Sharpie `6` | Board that lost custom firmware (live probe confirmed mainline `0.5.6`, serial `0x0000207835843056`); detached actuator & red magnetic encoder cap on floor; blue buck PCB visible in front of board |

### 3. Shared Daisy-Chained UART4 Bus (PROVEN!)
- Close-ups of ALL THREE boards (`photos/08..11*.jpg`) show a 3-pin white JST plug on `GPIO1`/`GPIO2` (`UART4 TX/RX`) with **two white/grey wires spliced together at each connector**, daisy-chaining all three ODrives onto a **single shared UART bus** at **`460,800` baud**.
- **Consequence:** Because all 3 ODrives hear the exact same UART stream (`A 1..A 6`, `P 3`, `P 2`, `G ...`), each board **MUST** have its own unique `drive_id` (`120` for Board 1–2, `121` for Board 3–4, `122` for Board 5–6). Board 3–4 previously having `drive_id = 120` caused Axes 3 & 4 to mirror Axes 1 & 2!

> **SAFETY WARNING — EXPOSED BARE COPPER SPLICES:**
> On Boards 3–4 (`photos/09-board34-odrive-blue-wires-2026.jpg`) and 5–6 (`photos/11-board56-transformer-buck-diodes-2026.jpg`), the twisted UART wire splices above `GPIO1/GPIO2` and the bare copper encoder shield braids at the `M0`/`M1` JST plugs are uninsulated and hover millimeters above exposed PCB traces and 24V pads. Wrap those splices cleanly with Kapton tape or heat-shrink tubing before closing the housing!

---

## Axis-to-ODrive Mapping

From `reference/actuator-calibration-2021-07.pdf`:

| ODrive Board | `drive_id` (Expected) | `M0` (`axis0`) | `M1` (`axis1`) | Base Position (`Base.png`) |
|---|---|---|---|---|
| **Board 1–2** | `120` (`0x78`) | **Axis 1** | **Axis 2** | Rear / Power Socket arm |
| **Board 3–4** | `121` (`0x79`) *(currently misconfigured as `120` in `axis3-4.json`!)* | **Axis 3** | **Axis 4** | Front-Right arm |
| **Board 5–6** | `122` (`0x7a`) *(from Sector 11 NVM; STM32 serial `0x0000207835843056`)* | **Axis 5** | **Axis 6** | Front-Left arm |

> **CRITICAL SAFETY RULE (from PeterW's ODrive 3.6 setup guide):**
> Once an axis is calibrated (`pre_calibrated = True`), **NEVER swap the 3 motor phase wires** without re-running full motor+encoder calibration! Swapping phases after saving calibration causes immediate runaway commutation and can destroy the ODrive MOSFETs or overheat the brake resistor within seconds.
