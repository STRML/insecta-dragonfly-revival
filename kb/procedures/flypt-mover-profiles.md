# FlyPT Mover Profiles Comparison

Two `.Mover` configuration files exist in this repository, corresponding to the **two completely different firmware/comms architectures**.

---

## Side-by-Side Comparison

| Attribute | `DragonFly_Info base/DragonFly.Mover` | PeterW FlyPT 3.6.0 Beta native-ODrive profile |
|---|---|---|
| **FlyPT Mover Version** | `3.5.3` | `3.6.0 Beta` (compatible with 3.6+/3.7+) |
| **Target ODrive Firmware** | **Insecta Custom `0.4.8-dev`** | **Official Stock ODrive `0.5.4` / `0.5.6`** |
| **Telemetry Source** | `Assetto Corsa (MMF)` + `LOOP` sine generator | `Assetto Corsa (MMF)` |
| **Output Transport** | 1× **UDP** (`255.255.255.255:20108`, `5 ms` interval) + 1× **Serial** (`460800` baud, `10 ms` interval) | 3× **Direct USB Serial** (`COM3`, `COM4`, `COM6` @ `115200` baud, `2 ms` interval) |
| **Start / Stop Strings** | Start: `P3<13>` (`5000 ms`) · Stop: `P2<13>` | *(empty — native ODrive enters closed loop on boot)* |
| **Send String** | `A <Axis1a> <Axis2a> <Axis3a> <Axis4a> <Axis5a> <Axis6a> 0 0 100 100 100 100 100 100<13>` | • `COM3`: `p 0 <TAxis6a> <13>p 1 <TAxis1a> <13>`<br>• `COM6`: `p 0 <TAxis2a> <13>p 1 <TAxis3a> <13>`<br>• `COM4`: `p 0 <TAxis4a> <13>p 1 <TAxis5a> <13>` |
| **Setpoint Units** | 16-bit integer (`0..65535`) | Floating-point motor **Turns** (`<TAxisXa>`, `DislocationByTurn = 15 mm`) |
| **Actuator Output Filter** | `VALUE` (unfiltered; soft limits enforced in Insecta firmware) | `ADD(CROP(VALUE;-180.00;210);190.000)` → clamps mm stroke to `[10 mm, 400 mm]` (`0.67..26.67` turns @ 15 mm pitch) |
| **Rig Geometry (`L1/L2/L3/L4/Mid/Range`)** | `1030 / 125 / 125 / 1030 / 1025 / 200 mm` | `1500 / 105 / 105 / 1500 / 1150 / 430 mm` *(PeterW's placeholder — **MUST be changed to Sam's actual rig dimensions!**)* |
| **Rig Axis Key Order (`key0..5`)** | `Axis2a, Axis3a, Axis4a, Axis5a, Axis6a, Axis1a` | `Axis1a, Axis2a, Axis3a, Axis4a, Axis5a, Axis6a` |

---

## Important Notes

1. **Axis-Pair Grouping Mismatch in PeterW FlyPT 3.6.0 Beta native-ODrive profile:**
   - Look closely at the COM port send strings in PeterW FlyPT 3.6.0 Beta native-ODrive profile: PeterW paired `(Axis6, Axis1)`, `(Axis2, Axis3)`, and `(Axis4, Axis5)` on the three ODrives.
   - However, Sam's ODrive JSONs (`axis1-2.json`, `axis3-4.json`, `axis5-6.json`) and `Actuator calibration procedure - July 2021.pdf` indicate Sam's physical wiring pairs **(Axis 1 & 2)**, **(Axis 3 & 4)**, and **(Axis 5 & 6)** on each ODrive!
   - **Verify which physical actuators belong to each COM port and update the send strings before connecting all 6 axes under load.**
2. **Insecta's FlyPT Washout Filter Advice (`"Insecta Tech - The Roach"`, XSimulator Feb 2020):**
   - For sharp response without sluggishness: `EMALP` around `50–200` (higher = smoother) and `EMAHP` up to `500` (return-to-center speed); Jonathan cited `LP=200, HP=500` for flight sims (*DCS World*).
3. **2 ms Streaming Caution:**
   - On Insecta's `0.4.8-dev` firmware, `2 ms` serial intervals caused ODrive lockups for community builders (`chiarelloa`, `Batty`) — keep `5 ms` or higher on Insecta firmware. Native `0.5.6` handles `2 ms` cleanly.
