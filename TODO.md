# Next Steps (Bringup Queue)

**Current rig state:** All 3 `ODrive v3.6-24V` boards are flashed to Track A unlocked `0.4.8-dev` (`drive_id` = `120 / 121 / 122`, `trav_upper_lim = 140000`, `vel_limit = 204800`, `Ipeak = 70 A`). **Axes 1-5** boot into `CLOSED_LOOP_CONTROL` and lift/park together cleanly on **`P3` / `P2` over Ethernet (`en6`, `255.255.255.255:20108`)** to dead center (`pos = 70000`). Board 5-6 (`M0` and `M1`) and all 6 `AS5047P` encoders (Axis 6 calibrated with `offset = -3638`) are proven healthy. **Axis 6 is currently parked in `IDLE` (`startup_* = False`) with its 3-pin motor plug disconnected.** USB remains plugged into Board 5-6 (`0x0000207835843056`).

1. **Find and fix Axis 6's `~0.016 Ohm` Phase B-C short (power OFF first):**
   - Proven to be on Axis 6's cable/plug/motor side (swapping Axis 5 and Axis 6 3-pin plugs moved the `3.4x` B-C current spike from `M1` to `M0`, while `M1` drove Axis 5 at a balanced `6.7 / 6.7 / 6.8 A`; `~0.016 Ohm` matches ~1.5 m of motor cable round-trip).
   - Unscrew Axis 6's **3-pin aviation plug backshell** and inspect the 3 solder cups for stray strands, solder whiskers, or crushed heat-shrink bridging two pins.
   - Inspect where the **3 thick motor phase wires exit Axis 6** (under/around the red CNC endcap, cable clamp, or bullet connectors under the sleeve) for pinched insulation or touching conductors.
   - While power is off, also insulate the bare-copper twisted white `GPIO1/GPIO2` UART splices above Boards 3-4 and 5-6 (checklist in [plans/05-sams-rig-checklist.md](plans/05-sams-rig-checklist.md)).
   - Re-verify balanced `Ia / Ib / Ic` at `10 A` on `M1`, then re-enable `startup_encoder_index_search = True` and `startup_closed_loop_control = True` on Board 5-6 `axis1` (`control_mode = 3`).

2. **Solve why the PSU Ethernet bridge forwarded `P3` and `P2` but not `A` frames:**
   - During live UDP `A` streaming from Mission Control (`en6`, `255.255.255.255:20108`), `P3` and `P2` reached all 3 boards cleanly, yet Board 5-6 remained in `control_mode = 3` (`pos_sp = 70000`) for both 14-arg Mover `A` frames and 2-arg `A 5` frames (while direct USB CDC `G` + `A 5` immediately switched Board 5-6 to `mode = 2` and updated `vel_ramp = 230400`).
   - Snap a close-up photo of the **green Ethernet-to-UART bridge PCB** inside the PSU housing (IC markings + wiring) and check its exact UDP-to-UART4 translation / framing expectations (rate, separator, header, or bridge config).

3. **First 6-axis lift/park + live motion test:**
   - Once Axis 6's B-C short is fixed and UDP `A` frames are reaching all 3 boards, power ON, **wait at least 25 seconds** for automatic `t = 24 s` bottom-deadstop homing, apply safe Track A tuning `100 40 50 50 0 100` (`vel_limit = 100` because of the `0x0802068a` `vdiv` bug), and verify `P3` lift -> gentle single-DOF Heave/Pitch/Roll -> `P2` park in `gui/server.py` (then `build/profiles/DragonFly-TrackA-Safe.Mover`).
