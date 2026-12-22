# Hardware E-Stop Design for the Insecta Dragonfly

Engineering guide for adding a real, fail-safe Emergency Stop (E-stop) to the Dragonfly 6-DOF motion simulator - covering both reusing an existing **Fanatec Podium Kill Switch** and ordering an off-the-shelf mains-rated inline E-stop box.

---

## Critical Dragonfly Safety Constraints

Before cutting any wire, two electrical/mechanical properties of this rig dictate where an E-stop MUST sit:

1. **NEVER break the 24V DC bus between the ODrives and the bulk capacitor / rectifier banks.**
   - Under hard braking or descent, the 6 BLDC motors regenerate high current back into the DC bus.
   - If a DC contactor opens between the ODrives and the `1000 uF 35 V` cap banks, bus voltage spikes instantly past `35-40 V` and destroys ODrive MOSFETs (`DRV8301` / `NTMFS5C612NL`).
   - **Always interrupt AC mains UPSTREAM of the IEC C14 inlet / toroidal transformer.** Cutting AC mains removes all incoming power while leaving the rectifier cap banks + `0.5 Ohm` brake resistors connected to absorb residual motor regen safely.
2. **Expect controlled gravity settle (`15 mm` ballscrews back-drive).**
   - Unlike 5 mm leadscrews, `15 mm` pitch ballscrews do not self-lock. When AC power is cut, the platform will back-drive gently down to the red bottom bumpers over ~1-2 seconds.
   - Keep legs, cables, and tools clear of the scissor/Y-frame pinch zones underneath the upper deck.

---

## Option 1: Reuse Your Fanatec Podium Kill Switch (Contactor Box, ~$25-35)

The **Fanatec Podium Kill Switch** (black ~4x4x2" box with latching red mushroom E-stop + blue momentary power button + **RJ12 6P6C** cable) uses a **low-voltage signal switch** over thin ribbon wire.

> **WARNING:** Never route 120V/240V AC mains directly through the Fanatec RJ12 cable or switch block. Use the Fanatec's **Normally Closed (NC)** loop strictly as a low-voltage (12V or 24V DC) pilot signal controlling a mains-rated AC contactor!

### Fanatec Podium Kill Switch RJ12 (6P6C) Pinout
Holding the RJ12 plug with the locking tab **UP**, counting pins **1 -> 6 left to right** *(verify with a multimeter in continuity mode before wiring — wire colors vary by cable batch)*:

| RJ12 Pin | Signal | Behavior |
|---|---|---|
| **Pin 1** | Power Button LED `+` | 12V/24V LED anode (optional status indicator) |
| **Pin 2** | Power Button LED `-` | LED cathode |
| **Pin 3** | **E-Stop NC** | Closed (continuous to Pin 6) when pulled out / safe; **OPENS when slammed** |
| **Pin 4** | **E-Stop NO** | Open when pulled out; **CLOSES to Pin 6 when slammed** |
| **Pin 5** | Unused | — |
| **Pin 6** | **Common Return** | Shared common for E-stop contacts & blue power button |

### Recommended Fail-Safe Wiring (NC Pilot Loop -> 2-Pole AC Contactor)

```
120V AC Wall ──► [2-Pole 25A-40A AC Contactor (24V DC Coil)] ──► IEC C14 to Dragonfly
                         ▲                   │
                         │ (Coil A1 / A2)    │
  24V DC Wall-Wart (+) ──┴──► [Fanatec RJ12 Pin 3 (NC)] ──► [Pin 6 (COM)] ──► 24V (-)
```

Why this topology is **fail-safe**:
- **Slam the red mushroom:** Pin 3 -> Pin 6 opens -> contactor coil de-energizes in <15 ms -> AC mains hot & neutral both disconnect immediately.
- **Cable gets yanked or cut:** RJ12 unplugs -> NC loop opens -> contactor immediately drops AC mains!
- **Power flickers:** Add a simple **latching Start/Stop seal-in** using the Fanatec's blue momentary button (or a panel push-button) across the contactor's auxiliary NO contact so power cannot unexpectedly turn back on when you twist-release the mushroom button until you press Start!

### Parts List for Option 1 (~$30)
- **2-Pole 25A-40A DIN-rail AC Contactor with 24V DC coil** (e.g. Schneider `A9C20132` or Baomain `HC1-25 24VDC` — ~$15-25)
- **Small 24V DC 1A plug-in wall adapter** (powers contactor coil + optional LED ring via 1k resistor — ~$8)
- **RJ12 6P6C breakout board / keystone jack** (no need to cut the Fanatec cable — ~$5)
- **Small plastic project enclosure + 14 AWG NEMA 5-15 pigtail in/out** (strain-relieved — ~$12)

---

## Option 2: Off-the-Shelf Mains Inline E-Stop Box (~$25-45, Zero Wiring)

If you want zero DIY mains wiring, put a UL-listed 15A/20A 120V inline E-stop directly between the wall outlet and the Dragonfly's AC power cord:

- **Industrial 20A Inline Mushroom E-Stop Cord Box** (NEMA 5-15P plug in, NEMA 5-15R receptacle out, 22 mm twist-to-release latching red mushroom switch rated 16A-20A @ 125VAC) — mount right next to the cockpit seat!
- **Workshop alternative:** *POWERTEC 71575* / *71054* 120V 15A Dual-Voltage Paddle Safety Switch (big slap-to-kill red paddle, mounts to aluminum extrusion rig with 2 bolts).
- **Check inrush:** The Dragonfly's toroidal transformer already has an internal `ATE RB50 8R2 J` (`8.2 Ohm`, 50 W) AC soft-start resistor on Board 1-2 (`photos/08-board12-odrive-softstart-2026.jpg`), so a standard 15A/20A switch handles turn-on cleanly.

---

## Option 3: Software "Soft-Park / Freeze" Layer (Secondary Convenience Only)

Our `gui/` **Dragonfly Mission Control** app provides instant keyboard E-stop (`Space` or `Esc`) that disarms output, kills calibration/waves, and sends:
- **`5x P2\r`** on Ethernet UDP (Controlled Smooth Park — retracts all 6 axes smoothly at `-0.1 * trav_upper_lim` to bottom rest; clicking **Freeze** on UDP stops streaming `A` frames so the 150 ms `charge_pump` latches `hold_zero`), or
- **`2x P 1\r`** on direct USB CDC (Immediate Freeze — halts live motion stream & holds current position). The rig is still raised, so Mission Control refuses `P 3` until you Park and the 11.5 s descent finishes.

You can also connect the Fanatec's **NO** contact (Pin 4 & 6) to a $4 USB-HID microcontroller (RP2040 / Pro Micro sending `Space`/`Esc` to the PC) for a cockpit-mounted **Soft Park** button — **always paired with a physical hardware AC mains cutoff (Option 1 or 2)**, never as the sole E-stop!
