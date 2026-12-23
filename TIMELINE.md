# Timeline: reviving my Insecta Dragonfly (2019-2026)

A chronological log of what happened from ordering an Insecta Tech Dragonfly 6-DOF motion simulator in 2019 to cracking its locked STM32 firmware and putting it back on the bench in December 2026.

---

## 2019 - The order

- **September 2019:** Ordered a Dragonfly 6-DOF Stewart-platform motion simulator from Insecta Tech (Robson CNC, Pretoria, South Africa). At the time Insecta was transitioning from early belt-driven prototypes (documented by `Red_shift` on XSimulator in January 2019) to compact ballscrew actuators driven by three `ODrive v3.6-24V` controllers.

## 2020 - COVID delays and a redesign that never shipped

- **June 2020:** Received a progress update describing parallel actuator production, COVID air-freight bottlenecks, a planned Android setup tablet, and a complete custom electronics pivot (TI motor-control MCU, 50 kHz GaNFET power stage, iC-Haus 22.7-bit hollow-shaft optical encoder, 20 mm pitch ballscrews).
- None of that custom TI/iC-Haus hardware ever shipped on my unit. When the rig eventually arrived, it was built on three off-the-shelf `ODrive v3.6-24V` boards, `ams AS5047P` 4096-CPR magnetic encoders, and `15 mm` pitch ballscrews.

## 2021 - Delivery with zero documentation

- **Late 2021:** Two years after ordering, the crate arrived at a US port with zero shipping notice, zero documentation, zero software, and no calibration sheet. Clearing customs took four months, and the rig had minor shipping damage. Another Dragonfly owner (`Will974`) later told me the founder mentioned my unit may have been the last Dragonfly Insecta ever built.
- With no manual, assembly had to be worked out from reference photos (`Base.png`, `Platform.png`) alone.

## April-May 2023 - First assembly and discovering the UDP protocol

- **April 23, 2023:** Got an email reply confirming the rig's Ethernet port listens for plain ASCII commands over UDP port `20108`: `P3` to lift to center height and `P2` to park.
- **April 29 - May 5, 2023:** Assembled the Y-frame base, mounted the central PSU housing, bolted up the six actuators, and rigged the upper platform pushrods in the basement.

<table>
  <tr>
    <td><img src="photos/01-base-frame-assembly-2023.jpg" alt="Y-frame base layout on basement floor in April 2023" width="430"><br><sub>April 29, 2023: base Y-frame layout</sub></td>
    <td><img src="photos/02-hexapod-first-assembly-2023.jpg" alt="First full mechanical assembly of the Dragonfly hexapod in May 2023" width="430"><br><sub>May 2, 2023: first full mechanical assembly</sub></td>
  </tr>
</table>

## August 2023 - First lift, uneven axes, and firmware loss

- **August 21-22, 2023:** Connected FlyPT Mover over UDP `255.255.255.255:20108` and got the rig to lift on all six actuators for the first time.
- Motion was immediately flaky: pairs of actuators lagged behind each other, rose to different heights, or refused to wake up. Soon after, one of the three ODrive boards (Board 5-6) lost its working firmware state.

<table>
  <tr>
    <td><img src="photos/03-rig-lifted-all-six-axes-2023.jpg" alt="Dragonfly lifted on all six axes with amber LEDs glowing" width="430"><br><sub>August 21, 2023: first full lift on all six axes</sub></td>
    <td><img src="photos/04-rig-lifted-flypt-mover-2023.jpg" alt="Dragonfly lifted while driven by FlyPT Mover on laptop" width="430"><br><sub>August 22, 2023: testing poses with FlyPT Mover</sub></td>
  </tr>
</table>

## October-November 2023 - Backups, ST-Link dump, and radio silence

- **October 15-16, 2023:** Pulled JSON backups from the working boards (`odrive/axis1-2.json`, `odrive/axis3-4.json`) via `odrivetool`, opened the central electronics bay, and used an ST-Link V2 to dump `odrive/firmware-axis-56.bin` (1 MB) from Board 5-6.
- At the time I assumed the readback had failed or was unusable because flashing stock ODrive firmware onto the broken board wouldn't make it respond to the rig, and flashing copied firmware onto another board didn't work either.
- **November 2023:** The founder told me he had lost the source code for his custom ODrive firmware, said he was rewriting it and would send it "tomorrow," and then stopped answering all email permanently.

<table>
  <tr>
    <td><img src="photos/05-central-electronics-bay-2023.jpg" alt="Central electronics bay showing ODrive board and rectifier banks" width="430"><br><sub>Central bay: ODrive v3.6-24V, brake resistor, rectifier/cap banks</sub></td>
    <td><img src="photos/06-toroidal-psu-and-bridge-2023.jpg" alt="Toroidal transformer and Ethernet-to-UART bridge PCB inside central housing" width="430"><br><sub>Toroidal transformer and Ethernet-to-UART bridge PCB</sub></td>
  </tr>
</table>

## February-June 2024 - XSimulator community and "Project Phoenix"

- **February 18, 2024:** Posted on XSimulator ([thread 18533](https://www.xsimulator.net/community/threads/reading-back-odrive-3-6-24v-firmware.18533/)) asking how to clone firmware off a working `ODrive 3.6 24V`.
- **April 28 - May 21, 2024:** XSimulator member `PeterW` (`Wickie`) volunteered to help migrate the rig onto official stock ODrive firmware ("Project Phoenix"). From my JSON backups he worked out the actuator specs I didn't have (`15 mm` ballscrew pitch, `4` pole pairs, `4096` CPR encoders) and wrote a full setup and PID-tuning procedure for high-pitch ballscrews.
- **June 23, 2024:** `Will974` confirmed why cloning had failed: Insecta generated per-board serial-locked firmwares that refused to run on any other ODrive board.
- Pulling all six heavy actuators off the platform to bench-calibrate them one by one stalled out while life took over, and the rig sat untouched in the basement.

## January 2026 - Community ODrive 0.5.6 6-DOF fork

- **January 23, 2026:** XSimulator user `chiarelloa` ([thread 19828](https://www.xsimulator.net/community/threads/wip-6dof-odrive-bldc-cnc-diy-build.19828/)) dropped the old Insecta/SilentChill firmware due to streaming freezes and published a patched open-source ODrive `0.5.6` tree (`ODriveFirmware-0.5.6-MODIFIED-SRC.tar.gz`) adding `trav_lower_lim` / `trav_upper_lim` soft travel limits.
- Its precompiled binaries were built for `v3.6-56V` (fatal to flash on `v3.6-24V` hardware), but the source tree gave a clean path to compile a native `v3.6-24V` build.

## December 2, 2026 - Cracking the firmware and powering back on

Everything clicked in a single teardown and reverse-engineering session:

1. **The October 2023 ST-Link dump was completely intact.** Disassembling `odrive/firmware-axis-56.bin` with `arm-none-eabi-objdump` revealed:
   - Base firmware: ODrive `0.4.8-dev` (`0x000000`..`0x02d5ff`, 185,856 bytes), `UART4` at `460,800` baud.
   - Custom ASCII command jump table (`0x08021854`): `P0`-`P3`, `A`, `G`, `T 48` (RPM), `T 100` (4-channel bump), `E2` (throttle), `C` (config/telemetry), `x` (test move), `c8` (serial query).
   - **The exact 64-bit serial lock:** `ASCII_protocol_process_line()` at `0x08021808` compares live STM32 `serial_number` (`0x20001388`) against `0x0000207835843056` at `0x0219a0` and branches at `0x02181a` (`12 d0` = `beq.n`). Flipping one byte (`12 d0` -> `12 e0`) removes the lock across the entire firmware.
   - Sector 11 (`0x0e1680`) still held Board 5-6's original factory calibration (`drive_id = 122`, `offset = 4077 / -3638`, `R = 0.0315 / 0.0293 Ohm`, `L = 89.3 / 87.9 uH`).
2. **Root-caused the 2023 uneven lift and lag:**
   - `axis1-2.json` and `axis3-4.json` both had `drive_id = 120` (Board 3-4 should be `121`).
   - Board 1-2 ran `vel_limit = 204800`, while Boards 3-4 and 5-6 were capped at `10000` (20x slower).
   - Board 5-6 had `trav_upper_lim = 177000` instead of `140000` (+26% extra height).
   - Insecta's July 2021 calibration PDF had a copy-paste typo writing `encoder.config.pre_calibrated = 1` twice instead of setting `motor.config.pre_calibrated = 1`.
3. **Teardown and full hardware inventory:**
   - Photographed all three bays counterclockwise: all three boards confirmed `24V ODRIVE V3.6`, daisy-chained on a shared white/grey `GPIO1/GPIO2` UART4 bus (with bare-copper splices hovering over Boards 3-4 and 5-6 that need insulation).
   - Opened the detached Axis 6 endcap and identified the encoder PCB as a genuine **ams `AS5047P-TS_EK_AB` V5.0** magnetic encoder (`4096 CPR` ABI + index), with crusty solder joints on header `P2` and frayed braided sleeve to clean up before reassembly.
4. **Built both revival paths:**
   - Patched, NVM-stripped Insecta `0.4.8-dev` images (`tools/patch_insecta_fw.py`).
   - Recompiled `chiarelloa`'s open-source ODrive `0.5.6` from scratch for `v3.6-24V` (`tools/build_odrive_056_24v.py`, verified `11.0f` voltage-divider constant `0x3c113333` in the ELF).
5. **Powered the rig back on:**
   - Connected USB to the front-left board (brown phase wires). Live probe confirmed `serial_number = 0x0000207835843056` (exact match to the 2023 dump - 100% Board 5-6), `vbus_voltage = 20.968 V`, currently running mainline `0.5.6` from my earlier recovery attempt.
   - `axis0` (Axis 5) booted straight into `CLOSED_LOOP_CONTROL` with zero errors (`offset = 4074`, matching the 2023 Sector 11 NVM's `4077`). `axis1` (Axis 6) sits in `IDLE` waiting on its detached `AS5047P` endcap.

<table>
  <tr>
    <td><img src="photos/10-board56-odrive-brown-wires-2026.jpg" alt="Board 5-6 ODrive v3.6 24V with brown phase wires" width="430"><br><sub>Board 5-6 (brown phase wires, serial 0x0000207835843056)</sub></td>
    <td><img src="photos/12-detached-actuator-ballscrew-2026.jpg" alt="Detached Axis 6 actuator showing 15 mm ballscrew and dual guide rods" width="430"><br><sub>Detached Axis 6 actuator: 15 mm pitch ballscrew and dual guide rods</sub></td>
  </tr>
</table>

## December 2-3, 2026 - Live bench bring-up: all 3 boards flashed and 5 of 6 axes verified

- Probed all three boards over USB (`20.4-21.4 V` bus healthy) and discovered **all three** were running mainline ODrive `0.5.6` from earlier recovery attempts - making that October 2023 ST-Link dump (`odrive/firmware-axis-56.bin`) the only surviving copy of Insecta's firmware.
- Chose Track A (keeping the existing single Ethernet-to-UART4 bridge instead of running 3x USB) and flashed `build/insecta-0.4.8/insecta-0.4.8-unlocked-no-nvm.bin` (`185,856` bytes) onto all three boards over USB DFU (`odrv0.enter_dfu_mode()` + `dfu-util`, no ST-Link needed).
- **Live silicon proof of the 1-byte serial-lock bypass:** Boards 1-2 (`0x0000205135853056`) and 3-4 (`0x0000207c35853056`) both answered serial-gated `C 8 0` / `C 8 1` commands (`D1 T1001 0 ...`) despite having different STM32 UIDs from Board 5-6 (`0x0000207835843056`).
- Loaded unified configs (`drive_id` `120`/`121`/`122`, `trav_upper_lim = 140000`, `vel_limit = 204800`, `70 A`) using `tools/track_a_configure.py` and verified `ENCODER_INDEX_SEARCH` + `CLOSED_LOOP_CONTROL` with zero errors on **Axes 1, 2, 3, 4, and 5** (full log in [DEVICE_LOG.md](DEVICE_LOG.md)).
- Left **Axis 6** safely in `IDLE` (`startup_* = False`) pending endcap solder inspection and horizontal bench calibration.

## December 3, 2026 - Diffing Insecta 0.4.8-dev against stock ODrive 0.4.8

Before lifting the rig with a custom control UI (`gui/`), I pulled upstream ODrive `fw-v0.4.8` and diffed every function in `odrive/firmware-axis-56.bin` against stock `ODriveFirmware_v3.5-24V-0.4.8.elf`. That turned up five real bugs shipped inside Insecta's compiled firmware (full address-by-address map in [kb/firmware/insecta-vs-stock-odrive-0.4.8.md](kb/firmware/insecta-vs-stock-odrive-0.4.8.md)):

| Firmware bug / quirk | Address | What actually happens on silicon |
|---|---|---|
| `G` command `vel_limit` inversion (`vdiv.f32`) | `0x0802068a` | Divides by `vel_pct * 0.01` instead of multiplying. `100` gives `204,800 counts/s`; a "safe" `40%` sets `512,000 counts/s` (2.5x faster), `10%` sets `2,048,000` (10x faster), and `0` sets `+Inf`. |
| `P 3` lift sign bug + 8-9 s settling time | `0x08010364`, `0x08020ac2` | Position mode caps `|pos_err * pos_gain|` against `|vel_setpoint|` without copying sign. Calling `P 3` above `1.2x` target height drives **upward into the upper travel limit** instead of down to center. Full lift takes `8.03-8.94 s`, and incoming `A` frames hijack it early. |
| Overvoltage fault is unreachable dead code | `0x0800e2ec` | Copy-paste bug increments `undervolt_cnt` (`[r4, #76]`) instead of `overvolt_cnt` (`[r4, #80]`), then checks `[r4, #80] > 79`. `AXIS_ERROR_DC_BUS_OVER_VOLTAGE` can never trip; Board 1-2's old `v_ov = 25 V` setting could also disable the active 80% brake clamp, which needs `(2/3)*(v_ov - v_init) >= 2.0 V`. At the unified `25.92 V` and the measured `21.447 V` bus the margin is `2.98 V`, so the clamp works. |
| `P 1` soft-stop permanently crushes `vel_limit` | `0x080104b6` | Multiplies `config_.vel_limit *= 0.99` at 8 kHz down to `~1980 counts/s` (57.6 ms stop). Neither `P 0`, `P 2`, nor `P 3` restores it, leaving future moves crawling until a `G` command runs. |
| 150 ms `charge_pump` latch + 24 s boot auto-homing | `0x08010434`, `0x0800e312` | Good news: comms loss freezes all 6 axes at `vel = 0` in 150 ms (no runaway, no free-fall). Catch: `A` frames cannot clear the latch, so any `> 150 ms` gap freezes the board until `A -> P 0`, `P 3`, or a second `P 2`. A lone `P 0` or `P 2` re-latches one tick later. Also, boot automatically runs `-2000 counts/s` bottom-deadstop homing at `t = 24 s` without `P 3`, and `dead_lift` (`150` counts) + `x` test moves pass `vel_setpoint = 0` so neither can move the shaft. |

The Mission Control GUI (`gui/server.py`) and its stateful safety fuzzer (`tests/test_gui_safety.py`) now guard against every one of these firmware quirks directly (pinning `vel_limit = 100` on `G`, refusing `P 3` until the rig is known to be down (E-STOP and transport switches included), extending the `P 3` lockout to `10 s`, keeping `>= 15-20 Hz` `A` keepalives running while lifted, raising the `travel` floor to `20%`, and restoring `G` after `P 1`).

## December 4-5, 2026 - Axis 6 calibration, first 5-leg Ethernet lift, and cracking the USR-TCP232-T2 bridge

1. **Axis 6 bench-calibrated cleanly to the exact 2023 count:** After reseating Axis 6's `AS5047P` endcap and laying the actuator horizontal on the floor, full calibration on Board 5-6 (`axis1`) finished in `14.3 s` with `0x0` errors across every subsystem: `R = 0.02953 Ohm`, `L = 86.28 uH`, `offset = -3638` (`float = 0.420`, an exact single-count match to the October 2023 Sector 11 NVM `-3638`), `span = 8923`, `idx_found = True`, and closed-loop hold `Iq = -0.03 to -0.31 A`.
2. **Isolated Axis 6's Phase B-C short (and cleared Board 5-6):** When Axis 6 commanded `30-36 A` during high-current deadstop moves, Board 5-6's USB hung (`ValueError: The device has no langid`). A full 1 MB DFU flash readback (`0` byte diffs on code flash, intact Sector 11 NVM), `drv_fault = 0` readback, `0.510 V` MOSFET body-diode checks, live `Ia / Ib / Ic` current sampling, and an **`M0 <-> M1` 3-pin Amass `MT60` plug swap test** isolated the culprit cleanly:
   - **Board 5-6 (`M0` and `M1`) is 100% healthy:** `M1` driving Axis 5's motor pulled a balanced `Ia = 6.75 A / Ib = 6.67 A / Ic = 6.81 A` (`err = 0x0`, `drv_fault = 0`).
   - **Axis 6's external path has a solid Phase B-C short:** The fault moved onto `M0` with Axis 6's plug (`Ia = 9.51 A`, `Ib = 31.49 A`, `Ic = 32.43 A` - `3.4x` only when `V_b != V_c`, rock-steady `2.6x` across two 25 s `5 A` cable-wiggle tests). A linear differential fit across all 4 stalled runs (`V_BC,cmd = 0.192 V + 10.5 mOhm * I_BC`, `R^2 = 0.9994`) leaves only `~2.5-4.5 mOhm` outside ODrive's `6-8 mOhm` on-board series path, pointing straight at or near the yellow **Amass `MT60`** plug (and explaining why `30-36 A` commanded actually drove `~128-157 A` avg / `~140-185 A` peak against the diode bus bar, glitching the STM32F405 into `HardFault_Handler()`).
3. **First synchronized 5-leg Ethernet lift (`en6`) & macOS `IP_BOUND_IF` fix:** With Board 5-6 saved safely (`axis0` startup ON, `axis1` in `IDLE` with its 3-pin motor plug disconnected), macOS turned out to route `255.255.255.255:20108` out `en0` (Wi-Fi) even after `bind(('169.254.x.x', 0))`. Pinning the UDP socket to `en6`'s interface index via `IP_BOUND_IF` (`25`) fixed Ethernet delivery immediately - Axes 1, 2, 3, 4, and 5 lifted together on `P3` to dead center (`pos = 70000`, `Iq = 2.91 A`, `29.9 C`) and parked cleanly on `P2` (`pos = 41`, `err = 0x0`).
4. **Proved the PSU bridge is a transparent `USR-TCP232-T2`:** `P3` and `P2` worked over Ethernet while live roll/heave `A` frames did not. Close-up photos inside the central bay confirmed the green bridge PCB silkscreen is **`USR-TCP232-T2`** with zero microcontroller translator - meaning raw UDP `20108` bytes go straight to all three ODrives' `UART4` at `460,800` baud. `DragonFly.Mover`'s 14-arg `A <a1..a6> ...` line was silently dropped by `0.4.8-dev`'s `sscanf("A %u %f")` parser, and `P0` had to follow `A` (`A -> 20ms -> P0`) so `Axis::do_checks()` wouldn't immediately re-latch `hold_zero`. Photos also revealed an exposed bare-copper twisted UART4 splice right on the `USR-TCP232-T2` JST plug next to uninsulated AC spade lugs. Updated `gui/server.py`, `tools/udp_rig_test.py`, `build/profiles/DragonFly-TrackA-Safe.Mover`, and `tests/test_gui_safety.py` to native `G 0 100 ...` + atomic 6-line `A 1..6` UDP batches.

## December 22, 2026 - Axis 6 motor and MT60 plug teardown

- **Identified the real motor type:** Opening Axis 6 proved the actuator motors are repurposed **automotive EPS 12-slot, 8-pole (`4` pole-pair) inrunner BLDC motors** in a drawn steel cup wrapped in carbon-fiber vinyl (4-bolt scalloped flange, splined rotor shaft, black molded 3-ring busbar crown with 12 crimp hooks and 3 bare flat phase tabs: Brown, Yellow/Green, Blue). Exact OEM part number still TBD from the steel can / under the vinyl.
- **Moisture corrosion inside, but coils isolated from case:** Found heavy white oxidation crust on the rotor OD and orange rust across roughly half of the stator bore and lower coils, plus zero insulation on the 3 bare flat phase tabs. All 3 phase tabs still read open circuit (`1` / `OL`) to the bare steel motor case, and the rear rotor bearing spins smoothly.
- **Exposed bare Amass `MT60` solder cups:** Peeling back the outer black heat-shrink on Axis 6's yellow **Amass `MT60`** 3-pin motor plug revealed Insecta omitted the snap-on yellow nylon Y-divider rear cap and individual heat-shrink, leaving 3 bare `36 A` solder cups squeezed to **paper-thin clearances** under a single black sleeve (pinout and replacement specs filed in [kb/hardware/actuators-and-motors.md](kb/hardware/actuators-and-motors.md)). Ordered/selected genuine Amass `MT60` 5-pair packs with molded Y-divider rear caps (~$8).

<table>
  <tr>
    <td><img src="photos/16-axis6-motor-stator-rust-2026.jpg" alt="Axis 6 automotive EPS stator bore showing heavy orange rust and moisture corrosion" width="430"><br><sub>Axis 6 stator: 12-slot EPS inrunner with moisture/rust corrosion</sub></td>
    <td><img src="photos/19-axis6-mt60-plug-yg-blue-2026.jpg" alt="Axis 6 yellow Amass MT60 plug missing Y-divider cap with bare solder cups" width="430"><br><sub>Yellow Amass MT60: missing Y-divider cap, paper-thin solder cups</sub></td>
  </tr>
</table>

---

## Up next

1. Power OFF, run the binary cable-vs-stator check on Axis 6, clean loose rust/crust off the stator bore and rotor (no steel wool), insulate the 3 bare motor phase tabs, rebuild Axis 6's yellow **Amass `MT60`** plug with a snap-on Y-divider rear cap + individual heat-shrink (and audit the other 5 `MT60` plugs), and insulate all exposed bare-copper UART4 splices (Boards 3-4, 5-6, and the `USR-TCP232-T2` JST plug next to AC spade lugs).
2. Restart `python3 gui/server.py`, lift over `en6`, and verify live UDP Heave/waves over the transparent `USR-TCP232-T2` native `G 0 100` + `A 1..6` protocol.
3. Re-verify balanced `Ia / Ib / Ic` on Axis 6 (`M1`), re-enable Axis 6 startup flags, and run the first full 6-axis `P3`/`P2` lift + `build/profiles/DragonFly-TrackA-Safe.Mover` test.
