# Physical Safety & Gate-by-Gate Bring-Up Checklist

Use this progressive commissioning checklist for **both Track A and Track B**. Never skip a gate — a 6-DOF hexapod with 70 A / 15 mm-pitch ballscrews can bend clevises, crush fingers, or destroy ODrive FETs in milliseconds if an axis reverses or runs away.

---

## Pre-Flight Safety Checks (Before Every Power-On)

- [ ] **Hardware E-Stop / Main AC Cutoff** is within one-hand reach of the operator.
- [ ] **24V PSU bus voltage verified** (`vbus_voltage` reads `~20.4–21.5 V` idle on Sam's toroidal PSU; never `> 25.0 V` idle).
- [ ] **Brake resistors cool and firmly bolted** (`0.47 Ω` across `AUX+`/`AUX-` on all 3 boards).
- [ ] **Phase wire labels verified** (`1/2/3` match original sockets; zero swaps after calibration).
- [ ] **All actuators fully retracted** before powering on (mandatory for Track B; good habit for Track A).
- [ ] **Clear work zone** — no tools, cables, or hands near actuator tubes, U-joints, or under the platform.

---

## Gate 1 — Single-Board, Motors Disconnected (Logic & Comms Only)

- [ ] Flash firmware via ST-Link (`st-flash erase` + `st-flash write`).
- [ ] Power on 24V (motors unplugged). Connect USB and run `odrivetool`.
- [ ] Confirm `fw_version`, `serial_number`, `vbus_voltage`, and `dump_errors(odrv0)` == all zeros.
- [ ] Confirm UART/USB ASCII replies cleanly (Track A: `c8` returns `D1 T999 0 <serial>`; Track B: `r vbus_voltage` returns `~24.0`).

---

## Gate 2 — Single Actuator Bench Test (Mechanically Detached & Horizontal)

Repeat for each of the 6 actuators (`Axis 1`..`Axis 6`):

- [ ] Actuator detached from frame (with cribbing supporting the platform!), lying flat, piston extended **~15 cm** by hand.
- [ ] Run full calibration sequence (`AXIS_STATE_FULL_CALIBRATION_SEQUENCE`).
- [ ] Verify `dump_errors(odrv0)` == all zeros.
- [ ] Verify measured `phase_resistance ≈ 0.029–0.034 Ω` and `phase_inductance ≈ 80–100 µH` (large deviations indicate a loose phase wire or shorted winding!).
- [ ] Set **BOTH** `encoder.config.pre_calibrated = True` **AND** `motor.config.pre_calibrated = True`; enter `AXIS_STATE_IDLE`; run `odrv0.save_configuration()` and reboot.
- [ ] **Index-search direction test:** Power off, extend 15 cm by hand, power on. Confirm index search rotates smoothly without slamming toward full retraction.
- [ ] **Low-speed motion test:** Command small slow move (`+50 mm` out and back to `+10 mm`). Verify smooth motion, quiet operation, low idle current (`< 2 A`), and cool brake resistor/FETs.
- [ ] **Sign/direction verification:** Confirm a **positive** setpoint extends the piston **outward** on ALL 6 actuators identically! (If any axis retracts on positive command, flip its sign/direction now before bolting it onto the rig!)
- [ ] **Soft-limit verification:** Command a target slightly beyond `trav_upper_lim` and confirm firmware clamps cleanly without exceeding safe travel.

---

## Gate 3 — Unloaded 6-Axis Frame Test (All 6 Actuators Mounted, No Rider)

- [ ] Re-mount all 6 actuators cleanly; remove platform cribbing while keeping clearance around the frame.
- [ ] Double-check physical mapping: `Axis 1` (rear-left), `Axis 2` (rear-right), `Axis 3` (front-right-rear), `Axis 4` (front-right-outer), `Axis 5` (front-left-outer), `Axis 6` (front-left-rear) — cross-check against `DragonFly_Info base/Base.png` and `Platform.png`.
- [ ] Power on 24V: watch all 6 axes complete index search cleanly (verify zero errors via `C 7`/`C 8` or legacy `~/.cache/insecta/odrive04-venv` on Track A, or `dump_errors` in `odrivetool` on Track B).
- [ ] **Track A:** Wait **>= 25 s after PSU power-on** for automatic boot deadstop homing, then send `P3\r` (wait **10 s** for lift settle, with vdiv-safe tuning `100 40 50 50 0 100` — never `< 100` on `VEL_LIM`, and never re-send `P3` while lifted!). Watch all 6 actuators rise **level and in unison** to center height.
- [ ] **Track B:** Connect FlyPT Mover with `Gain = 0.25` and `Range` conservative; watch platform rise level to center.
- [ ] **Single-DOF sign check using Mover manual sliders (small ±10 mm / ±2° excursions):**
  - `+Heave` → platform moves straight **UP** (all 6 extend equally)
  - `+Pitch` → nose tilts **UP** (front axes extend, rear retract)
  - `+Roll` → tilts consistently left/right without twisting
  - `+Surge` → slides forward/back cleanly without binding
  - `+Sway` → slides left/right cleanly
  - `+Yaw` → rotates smoothly around vertical axis
- [ ] **Park test:** Track A send `P2\r` (Track B park in Mover) → verify all 6 axes lower smoothly together to bottom without overvoltage trips (`vbus_voltage` stays `< 25.9 V`).

---

## Gate 4 — Loaded & Live Telemetry Test (Rider Seated)

- [ ] Sit on parked platform; lift to center (`P3` or Mover connect). Verify holding currents stay comfortably below `current_cont = 40 A` (`odrv*.axis*.motor.current_control.Iq_measured`).
- [ ] Run gentle FlyPT Mover sine loop (`Heave` ±30 mm, `Pitch`/`Roll` ±5°) for 5 minutes.
- [ ] Immediately check temperatures after 5 minutes (IR thermometer or `get_inverter_temp()`):
  - ODrive MOSFETs: `< 65 °C` (soft throttle starts at `100 °C`)
  - Brake resistors: warm is normal, scorching/smoking means excessive regen or miscalibrated `brake_resistance`
  - BLDC motor housings: `< 60 °C`
- [ ] Launch **Assetto Corsa** with Mover `Gain = 0.4` → gradually increase to desired feel (`0.8–1.0`) while checking for any UART/USB dropouts or overvoltage/overspeed faults.

---

## Immediate Abort Criteria (Hit E-Stop Immediately If Seen)

- Any single axis fails to move while the other 5 lift (racks/binds the Stewart platform!).
- Audible high-frequency screaming, violent buzzing, or rapid oscillation on any actuator (unstable PID gain or wrong encoder direction).
- Smoke, burning smell, or sudden spike in brake resistor heat (swapped phase wires or runaway commutation).
- `vbus_voltage` spiking above `26 V` during rapid downward heave *(important: on Track A `0.4.8-dev`, `ERROR_DC_BUS_OVER_VOLTAGE` is unreachable dead code at `0x0800e2ec`, so watch `vbus` via `C 7`/Fibre directly rather than waiting for an OV fault!)*.
