# Next Steps (Bringup Queue)

**Current rig state:** All 3 `ODrive v3.6-24V` boards are flashed to Track A unlocked `0.4.8-dev` (`drive_id` = `120 / 121 / 122`, `trav_upper_lim = 140000`, `vel_limit = 204800`, `Ipeak = 70 A`). **Axes 1-5** boot into `CLOSED_LOOP_CONTROL` and lift/park together cleanly on **`P3` / `P2` over Ethernet (`en6`, `255.255.255.255:20108`)** to dead center (`pos = 70000`). Board 5-6 (`M0` and `M1`) and all 6 `AS5047P` encoders (Axis 6 calibrated with `offset = -3638`) are proven healthy. **Axis 6 is currently parked in `IDLE` (`startup_* = False`) with its 3-pin motor plug disconnected.** USB remains plugged into Board 5-6 (`0x0000207835843056`).

1. **Find and fix Axis 6's `~0.016 Ohm` Phase B-C short (power OFF first):**
   - Proven to be on Axis 6's cable/plug/motor side (swapping Axis 5 and Axis 6 3-pin plugs moved the `3.4x` B-C current spike from `M1` to `M0`, while `M1` drove Axis 5 at a balanced `6.7 / 6.7 / 6.8 A`; `~0.016 Ohm` matches ~1.5 m of motor cable round-trip).
   - Unscrew Axis 6's **3-pin aviation plug backshell** and inspect the 3 solder cups for stray strands, solder whiskers, or crushed heat-shrink bridging two pins.
   - Inspect where the **3 thick motor phase wires exit Axis 6** (under/around the red CNC endcap, cable clamp, or bullet connectors under the sleeve) for pinched insulation or touching conductors.
   - While power is off, also wrap electrical tape / heat-shrink around the exposed bare-copper twisted white `GPIO1/GPIO2` UART splices above Boards 3-4, Board 5-6, **and right on the `USR-TCP232-T2` JST plug** (next to uninsulated AC spade lugs!).
   - Re-verify balanced `Ia / Ib / Ic` at `10 A` on `M1`, then re-enable `startup_encoder_index_search = True` and `startup_closed_loop_control = True` on Board 5-6 `axis1` (`control_mode = 3`).

2. **Test live UDP wave / Heave motion over the transparent `USR-TCP232-T2` bridge:**
   - Hardware photos confirmed the green PSU bridge PCB is a **100% transparent `USR-TCP232-T2`** (no MCU translator), so `gui/server.py`, `tools/udp_rig_test.py`, and `build/profiles/DragonFly-TrackA-Safe.Mover` now send native ODrive `UART4` frames (`G 0 100 ...` + atomic 6-line `A 1..6 <u16>` batches + `A -> P0` unlatch) directly over UDP `20108`.
   - Restart `python3 gui/server.py`, wait `>= 25 s` after PSU power-on, lift with `P3`, and verify gentle **Heave** / **Heave Sine** moves the platform live!

3. **First full 6-axis motion & FlyPT Mover test:**
   - Once Axis 6's B-C short is fixed and all 6 legs are live, verify `P3` lift -> gentle single-DOF Heave/Pitch/Roll -> `P2` park in `gui/server.py`, then test [build/profiles/DragonFly-TrackA-Safe.Mover](build/profiles/DragonFly-TrackA-Safe.Mover).
