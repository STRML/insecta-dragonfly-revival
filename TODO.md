# Next Steps (Bringup Queue)

**Current rig state:** All 3 `ODrive v3.6-24V` boards are flashed to Track A unlocked `0.4.8-dev` (`drive_id` = `120 / 121 / 122`, `trav_upper_lim = 140000`, `vel_limit = 204800`, `Ipeak = 70 A`). Axes 1-5 are calibrated and verified in `CLOSED_LOOP_CONTROL`. Axis 6 (`Board 5-6 axis1`) is detached with its red `AS5047P` endcap off and parked safely in `IDLE` (`startup_* = False`). **Leave USB plugged into Board 5-6 (`0x0000207835843056`).**

1. **Reassemble Axis 6's `AS5047P` encoder endcap (power OFF first)** - checklist in [plans/05-sams-rig-checklist.md](plans/05-sams-rig-checklist.md):
   - Trim/heat-shrink the frayed braided sleeve, IPA-clean and inspect/reflow the rough P2 solder joints, verify the diametric shaft magnet is centered and intact, and bolt the red endcap back onto Axis 6.
   - While power is off, wrap tape or heat-shrink around the exposed bare-copper twisted white GPIO1/GPIO2 UART splices above Boards 3-4 and 5-6.

2. **Bench-calibrate Axis 6 horizontally** (keep Axis 6 detached, lying flat on the floor, extended ~10-15 cm, USB still on Board 5-6):
   - Launch Mission Control (`python3 gui/server.py`, backed by `~/.cache/insecta/odrive04-venv`) and open **Tab 3 (USB Calibration)**, or run the legacy Python `odrive==0.4.12` CLI (`DYLD_LIBRARY_PATH=/opt/homebrew/lib ~/.cache/insecta/odrive04-venv/bin/python3.11`).
   - Power on the PSU and spin Axis 6 by hand while in `IDLE` to confirm `encoder.shadow_count` tracks cleanly (`4096 counts/rev`, zero jitter or drift).
   - Run `AXIS_STATE_FULL_CALIBRATION_SEQUENCE`, save both `motor.config.pre_calibrated = True` and `encoder.config.pre_calibrated = True` plus `startup_encoder_index_search = True` and `startup_closed_loop_control = True` on `axis1`, and verify Axis 6 holds `CLOSED_LOOP_CONTROL`.

3. **Reattach Axis 6 and run first 6-axis lift/park over Ethernet** (keep a physical AC power cutoff within reach):
   - Power OFF, bolt Axis 6 back onto the rig, close the bay cover, and verify all 6 actuators are clear.
   - Power ON the PSU and **wait at least 25 seconds** for the `0.4.8-dev` firmware's automatic `t = 24 s` bottom-deadstop homing to finish before sending any UDP commands.
   - Apply safe Track A tuning `100 40 50 50 0 100` (`vel_limit = 100` is the slowest nominal speed because of the `0x0802068a` `vdiv` inversion bug - never send `vel_limit < 100` or `0`), then run a `P 3` lift (respect the full `10 s` lockout) and `P 2` park cycle via Mission Control or `tools/udp_rig_test.py`.

4. **First gentle FlyPT Mover motion test:**
   - Load `build/profiles/DragonFly-TrackA-Safe.Mover` (`NUDStartTime=10000`, `100 40 50 50 0 100`) and run slow single-DOF heave/pitch/roll checks before trying any game telemetry.
