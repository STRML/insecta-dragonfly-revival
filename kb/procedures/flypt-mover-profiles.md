# FlyPT Mover Profiles Comparison

Three `.Mover` configuration files exist in this repository: the original vendor profile (`DragonFly_Info base/DragonFly.Mover`), our hardened Track A transparent-bridge profile (`build/profiles/DragonFly-TrackA-Safe.Mover`), and PeterW's native stock ODrive profile.

---

## Side-by-Side Comparison

| Attribute | `DragonFly_Info base/DragonFly.Mover` *(original vendor)* | `build/profiles/DragonFly-TrackA-Safe.Mover` *(verified Track A)* | PeterW FlyPT 3.6.0 Beta native-ODrive profile |
|---|---|---|---|
| **FlyPT Mover Version** | `3.5.3` | `3.5.3`+ | `3.6.0 Beta` (compatible with 3.6+/3.7+) |
| **Target ODrive Firmware** | Insecta `0.4.8-dev` *(assumes MCU bridge translator)* | **Insecta `0.4.8-dev` over transparent `USR-TCP232-T2`** | **Official Stock ODrive `0.5.4` / `0.5.6`** |
| **Telemetry Source** | `Assetto Corsa (MMF)` + `LOOP` sine generator | `Assetto Corsa (MMF)` + `LOOP` sine generator | `Assetto Corsa (MMF)` |
| **Output Transport** | 1× **UDP** (`255.255.255.255:20108`, `5 ms`) + 1× **Serial** (`460800`, `10 ms`) | 1× **UDP** (`255.255.255.255:20108`, `5 ms`) + 1× **Serial** (`460800`, `10 ms`) | 3× **Direct USB Serial** (`COM3`, `COM4`, `COM6` @ `115200` baud, `2 ms`) |
| **Start / Stop Strings** | Start: `P3<13>` (`5000 ms` — too short!) · Stop: `P2<13>` | Start: `G 0 100 40 50 50 0 100<13>P3<13>` (`10000 ms`) · Stop: `P2<13>` | *(empty — native ODrive enters closed loop on boot)* |
| **Send String** | `A <Axis1a> ... <Axis6a> 0 0 100 100 100 100 100 100<13>` *(dropped on transparent `USR-TCP232-T2`!)* | `A 1 <Axis1a><13>A 2 <Axis2a><13>A 3 <Axis3a><13>A 4 <Axis4a><13>A 5 <Axis5a><13>A 6 <Axis6a><13>` | • `COM3`: `p 0 <TAxis6a> <13>p 1 <TAxis1a> <13>`<br>• `COM6`: `p 0 <TAxis2a> <13>p 1 <TAxis3a> <13>`<br>• `COM4`: `p 0 <TAxis4a> <13>p 1 <TAxis5a> <13>` |
| **Setpoint Units** | 16-bit integer (`0..65535`) | 16-bit integer (`0..65535`) | Floating-point motor **Turns** (`<TAxisXa>`, `DislocationByTurn = 15 mm`) |
| **Actuator Output Filter** | `VALUE` (unfiltered; soft limits enforced in Insecta firmware) | `VALUE` (soft limits in firmware; vdiv-safe `G` applied on start) | `ADD(CROP(VALUE;-180.00;210);190.000)` → clamps mm stroke to `[10 mm, 400 mm]` (`0.67..26.67` turns @ 15 mm pitch) |
| **Rig Geometry (`L1/L2/L3/L4/Mid/Range`)** | `1030 / 125 / 125 / 1030 / 1025 / 200 mm` | `1030 / 125 / 125 / 1030 / 1025 / 200 mm` | `1500 / 105 / 105 / 1500 / 1150 / 430 mm` *(PeterW's placeholder — **MUST be changed to Sam's actual rig dimensions!**)* |
| **Rig Axis Key Order (`key0..5`)** | `Axis2a, Axis3a, Axis4a, Axis5a, Axis6a, Axis1a` | `Axis2a, Axis3a, Axis4a, Axis5a, Axis6a, Axis1a` | `Axis1a, Axis2a, Axis3a, Axis4a, Axis5a, Axis6a` |

---

## Important Notes

1. **Why `DragonFly.Mover`'s 14-Arg `A` String Fails on Sam's Rig (Dec 5, 2026 Discovery):**
   - Hardware inspection proved Sam's green PSU Ethernet bridge is a **100% transparent `USR-TCP232-T2`** with zero MCU translator.
   - Because UDP bytes arrive raw at `UART4`, ODrive `0.4.8-dev`'s `sscanf("A %u %f")` parser drops `A 32767 32767 ...` silently (`32767` is not axis `1..6`).
   - Always use **`build/profiles/DragonFly-TrackA-Safe.Mover`** (or route through `gui/server.py`'s FlyPT Safety Proxy, which accepts both 14-arg Mover and native `A 1..6` and translates to native `G 0 100 ...` + `A 1..6` batches).
   - Also note `NUDStartTime = 10000` ms is required because `P 3` lift takes `8.03–8.94 s` (`5000 ms` sends `A` frames mid-lift and hijacks settling), and `G 0 100 40 50 50 0 100` pins `vel_pct = 100` to avoid the `0x0802068a vdiv.f32` velocity inversion bug!
2. **Axis-Pair Grouping Mismatch in PeterW FlyPT 3.6.0 Beta native-ODrive profile:**
   - Look closely at the COM port send strings in PeterW FlyPT 3.6.0 Beta native-ODrive profile: PeterW paired `(Axis6, Axis1)`, `(Axis2, Axis3)`, and `(Axis4, Axis5)` on the three ODrives.
   - However, Sam's ODrive JSONs (`axis1-2.json`, `axis3-4.json`, `axis5-6.json`) and `Actuator calibration procedure - July 2021.pdf` indicate Sam's physical wiring pairs **(Axis 1 & 2)**, **(Axis 3 & 4)**, and **(Axis 5 & 6)** on each ODrive!
   - **Verify which physical actuators belong to each COM port and update the send strings before connecting all 6 axes under load.**
3. **Insecta's FlyPT Washout Filter Advice (`"Insecta Tech - The Roach"`, XSimulator Feb 2020):**
   - For sharp response without sluggishness: `EMALP` around `50–200` (higher = smoother) and `EMAHP` up to `500` (return-to-center speed); Jonathan cited `LP=200, HP=500` for flight sims (*DCS World*).
4. **2 ms Streaming Caution:**
   - On Insecta's `0.4.8-dev` firmware, `2 ms` serial intervals caused ODrive lockups for community builders (`chiarelloa`, `Batty`) — keep `5 ms` or higher on Insecta firmware. Native `0.5.6` handles `2 ms` cleanly.
5. **Stop-String (`P2<13>`) Nuance & Profile Hygiene:**
   - `build/profiles/DragonFly-TrackA-Safe.Mover` keeps `<TXTStopString>P2&lt;13&gt;</TXTStopString>` (a single `P2<13>`), which works when stopping an **active stream** because `A` frames were just flowing within the last `150 ms` so `charge_pump` has not latched `hold_zero`.
   - If the output has been silent for `>= 150 ms` (or when stopping from outside FlyPT Mover), the `charge_pump` latch swallows the first `P2` - always send `P2` 3× (as `tools/udp_rig_test.py` and `gui/server.py` do).
   - Keep `.Mover` XML free of XML comments (`<!-- ... -->`) so FlyPT Mover's parser always loads cleanly, and keep Assetto Corsa `<CHKAutoConnect>False</CHKAutoConnect>` so opening the profile never auto-connects.
