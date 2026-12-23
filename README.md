# Reviving an Insecta Dragonfly 6-DOF motion simulator

[![Hardware](https://img.shields.io/badge/hardware-3x%20ODrive%20v3.6--24V-red)](kb/hardware/electronics-and-power.md)
[![MCU](https://img.shields.io/badge/MCU-STM32F405RGT6-blue)](kb/firmware/insecta-odrive-0.4.8-analysis.md)
[![Protocol](https://img.shields.io/badge/protocol-UDP%2020108%20%E2%86%92%20UART4%20460800-orange)](kb/firmware/protocol-udp-and-uart.md)
[![Status](https://img.shields.io/badge/status-bench%20bring--up%20in%20progress-brightgreen)](TIMELINE.md)

My journey reviving an abandoned **Insecta Tech Dragonfly** 6-DOF Stewart-platform motion simulator - from an undocumented 2021 delivery and a vanished vendor to disassembling its STM32 firmware, bypassing a hardcoded 64-bit board lock with a 1-byte patch, and building an open-source ODrive `0.5.6` (`v3.6-24V`) replacement.

If you own a stranded Insecta Dragonfly, Fire Ant, or ODrive-based 6-DOF rig, everything in this repo is here so you don't spend five years staring at a 100 kg paperweight.

<p align="center">
  <img src="photos/03-rig-lifted-all-six-axes-2023.jpg" alt="Insecta Tech Dragonfly 6-DOF Stewart platform lifted on all six ballscrew actuators" width="900">
</p>

## The short version

I ordered this Dragonfly in September 2019 from Insecta Tech (Robson CNC, Pretoria, South Africa). It showed up two years later with zero documentation, zero software, and no calibration sheet. By late 2023, one of the three `ODrive v3.6-24V` boards had lost its firmware, the vendor told me he had lost his custom firmware source code, and then he stopped replying entirely. `insecta.tech` is gone.

In December 2026 I went back through my old backups, including a 1 MB ST-Link dump (`odrive/firmware-axis-56.bin`) I had pulled in October 2023 and thought had failed. It didn't fail. The full custom ODrive `0.4.8-dev` binary and original Sector 11 NVM were sitting intact inside that file the entire time.

Disassembling it - and diffing the binary function-by-function against stock ODrive `fw-v0.4.8` - explained every mystery and uncovered five serious bugs baked into Insecta's shipped firmware:

1. **Why boards couldn't be cloned:** `ASCII_protocol_process_line()` at `0x08021808` compares the STM32's 64-bit hardware `serial_number` against a literal baked into flash at `0x0219a0`. On a mismatch, USB `odrivetool` still works, while every motion command over UART is silently dropped.
2. **Why the rig lifted unevenly and lagged for years:** The three boards shipped with conflicting configs - Board 1-2 and Board 3-4 both had `drive_id = 120`, Board 3-4 and 5-6 were capped at `vel_limit = 10000` (20x slower than Board 1-2's `204800`), and Board 5-6 had `trav_upper_lim = 177000` (+26% taller than `140000` on Axes 1-4).
3. **Why Board 5-6 stopped responding to the rig:** I had flashed mainline ODrive `0.5.6` onto it in 2024 while trying to recover it, which wiped Insecta's `460800`-baud `P2`/`P3`/`A`/`G` UART4 handler. Live USB probing on December 2, 2026 confirmed Board 5-6 is alive at `20.97 V`, and flashing unlocked `0.4.8-dev` brought Axes 1-5 straight back to synchronized Ethernet `P3`/`P2` lifts.
4. **Bugs inside Insecta's `0.4.8-dev` firmware itself:** Diffing `firmware-axis-56.bin` against stock `fw-v0.4.8` turned up an inverted `vdiv.f32` velocity limit (`0x0802068a`, where `40%` runs 2.5x faster than `100%`), a `P 3` sign bug that drives upward into the upper stop if called above `1.2x` center (`0x08010364`), unreachable overvoltage fault code (`0x0800e2ec`), a `P 1` soft-stop that permanently crushes `vel_limit` to `~1980 counts/s` (`0x080104b6`), and a 150 ms `charge_pump` latch that freezes motion until `A -> P 0`, `P 3`, or a second `P 2`. Full address-by-address diff: **[kb/firmware/insecta-vs-stock-odrive-0.4.8.md](kb/firmware/insecta-vs-stock-odrive-0.4.8.md)**.
5. **Why `DragonFly.Mover`'s 14-arg `A` line was ignored over Ethernet:** Close-up photos inside the PSU bay confirmed the green Ethernet bridge PCB is a **100% transparent `USR-TCP232-T2`** with zero microcontroller translator. UDP `20108` bytes hit all three ODrives' `UART4` raw (`460,800` baud), so commands must use native `G 0 100 ...`, `P3`/`P2`/`P0`, and 6-line `A 1 <u1>\r...A 6 <u6>\r` batches.

Read the full story in **[TIMELINE.md](TIMELINE.md)**.

## Hardware architecture

```
[PC: Mission Control / FlyPT Mover / test script]
        |  UDP broadcast 255.255.255.255:20108 (native UART4 ASCII: G 0 100 ..., P3/P2/P0, A 1..6)
        v
[USR-TCP232-T2 transparent Ethernet-to-UART bridge (zero MCU translator)]
        |  Shared daisy-chained UART4 @ 460,800 baud (GPIO1/GPIO2 JST splices)
        +---------------------------+---------------------------+
        v                           v                           v
[Board 1-2: ODrive v3.6-24V] [Board 3-4: ODrive v3.6-24V] [Board 5-6: ODrive v3.6-24V]
  drive_id = 120               drive_id = 121               drive_id = 122
  Yellow/Green phases          Blue phases                  Brown phases
  Axis 1 (M0) / Axis 2 (M1)    Axis 3 (M0) / Axis 4 (M1)    Axis 5 (M0) / Axis 6 (M1)
```

| Subsystem | Verified spec | Evidence |
|---|---|---|
| Motor drivers | 3x `24V ODRIVE V3.6` (STM32F405RGT6, `50W 0.5 Ohm` brake resistors) | Board silkscreen (`photos/08..11`), live `odrivetool` probe |
| Ethernet bridge | **`USR-TCP232-T2`** transparent Ethernet-to-UART4 (`UDP 20108` -> `460,800` baud) | Central bay PCB silkscreen inspection (Dec 5, 2026) |
| Power supply | Custom toroidal transformer (`14/07/21`) + axial diode bus + `1000 uF 35V` cap banks + `8.2 Ohm` AC soft-start | `20.97 V` live bus reading on Board 5-6 |
| Motors | Automotive EPS 12-slot, 8-pole inrunner BLDC motors wrapped in carbon-fiber vinyl, offset enclosed belt head, `4` pole pairs, `R ~ 0.031 Ohm`, `L ~ 89 uH` | `photos/15..17`, `axis1-2.json`, Sector 11 NVM, live calibration |
| Encoders | Genuine ams `AS5047P-TS_EK_AB` V5.0 magnetic rotary encoders (`4096 CPR` ABI + index) | `photos/14-as5047p-magnetic-encoder-endcap-2026.jpg` |
| Linear drive | `15 mm` pitch ballscrews, dual stainless guide rods, red bottom bumper, zero physical endstops | `photos/12-detached-actuator-ballscrew-2026.jpg` |
| Soft travel limit | `140,000` counts = `34.18` turns (~`512.7 mm` at `15 mm` pitch) | `axis1-2.json`, `axis3-4.json` |

<table>
  <tr>
    <td><img src="photos/07-rig-overview-teardown-2026.jpg" alt="Rig teardown overview with detached actuator and open electronics bay" width="430"><br><sub>December 2026 teardown: open central bay, Axis 6 detached</sub></td>
    <td><img src="photos/08-board12-odrive-softstart-2026.jpg" alt="Board 1-2 ODrive v3.6 24V with 8.2 Ohm soft-start resistor" width="430"><br><sub>Board 1-2: 24V ODrive v3.6, yellow/green phases, 8.2 Ohm soft-start</sub></td>
  </tr>
  <tr>
    <td><img src="photos/13-actuator-motor-belt-head-2026.jpg" alt="Actuator offset carbon-vinyl-wrapped automotive EPS BLDC motor belt head" width="430"><br><sub>Offset enclosed belt-drive head and carbon-vinyl-wrapped automotive EPS BLDC motor</sub></td>
    <td><img src="photos/14-as5047p-magnetic-encoder-endcap-2026.jpg" alt="ams AS5047P-TS_EK_AB V5.0 magnetic encoder PCB inside red CNC endcap" width="430"><br><sub>ams AS5047P-TS_EK_AB V5.0 magnetic encoder inside red CNC endcap</sub></td>
  </tr>
</table>

## Cracking the 64-bit serial lock

Inside `odrive/firmware-axis-56.bin`, `ASCII_protocol_process_line()` reads the 64-bit STM32 `serial_number` from RAM (`0x20001388`) and compares it against an 8-byte literal at file offset `0x0219a0` (`0x0000207835843056` - which turned out to be Board 5-6's exact hardware serial). That check only exists in one place in the binary:

```asm
08021808: ldr  r3, [pc, #0x18c]   ; &serial_number (0x20001388)
0802180a: ldrd r0, r1, [r3]       ; live 64-bit STM32 UID serial
0802180e: ldrd r2, r3, [pc, #0x18c] ; hardcoded literal at 0x0219a0 (0x0000207835843056)
08021812: eors r2, r0
08021814: eors r3, r1
08021816: orrs r3, r2
08021818: cmp  r3, #0
0802181a: beq.n 08021842          ; 12 d0 -> patch to 12 e0 (b.n 08021842)
```

- Patching `0x02181a` from `12 d0` (`beq.n`) to `12 e0` (`b.n`) unlocks the firmware for any `ODrive v3.6-24V` board.
- Stripping flash to `0x000000`..`0x02d5ff` (185,856 bytes) removes Board 5-6's Sector 10/11 NVM so another board never inherits wrong encoder offsets or motor R/L.
- `tools/patch_insecta_fw.py` automates both the NVM strip and either an unlocked build or a serial-retargeted build.

Full disassembly and custom UART command table (`P0`-`P3`, `A`, `G`, `T 48`/`T 100`, `E2`, `C`, `x`, `c8`): [kb/firmware/serial-lock-and-cloning.md](kb/firmware/serial-lock-and-cloning.md) and [kb/firmware/protocol-udp-and-uart.md](kb/firmware/protocol-udp-and-uart.md).

## Two revival tracks

Both firmware tracks are built and verified in this repo:

| | Track A: Patched Insecta `0.4.8-dev` | Track B: Open-source ODrive `0.5.6` (`v3.6-24V`) |
|---|---|---|
| Goal | Fastest path back to 6-DOF motion on original Ethernet/UDP wiring | Zero proprietary black-box firmware; full source + soft travel limits |
| Artifact | `build/insecta-0.4.8/insecta-0.4.8-unlocked-no-nvm.bin` | `build/odrive-0.5.6-24v/ODriveFirmware_v3.6-24V-0.5.6-dragonfly.bin` |
| Comms | Existing PSU Ethernet bridge (`UDP 20108` -> `UART4 460800`) | Direct USB or 3x `USR-TCP232-T2` (`115200` native ODrive ASCII) |
| Configs | `build/configs/track-a-insecta-0.4.8/` (`drive_id` 120/121/122 unified) | `build/configs/track-b-odrive-0.5.6-24v/` (`trav_upper_lim <= 34.0` turns) |
| Plan | [plans/01-track-a-revive-insecta-0.4.8.md](plans/01-track-a-revive-insecta-0.4.8.md) | [plans/02-track-b-open-source-odrive-0.5.6.md](plans/02-track-b-open-source-odrive-0.5.6.md) |

> [!CAUTION]
> **Do not flash `v3.6-56V` firmware onto a Dragonfly.** Community 6-DOF ODrive zips (including `odrive/wip-6dof-odrive-firmware.zip`) ship precompiled `.hex`/`.dfu` files built for `v3.6-56V` (`19x` bus voltage divider) and configs for 48V / 7 pole-pair / 8192 CPR / 10 mm pitch rigs. Dragonfly boards are `ODrive v3.6-24V` (`11x` divider, `4` pole pairs, `4096` CPR, `15 mm` pitch, no physical endstops). `tools/build_odrive_056_24v.py` recompiles from source with `CONFIG_BOARD_VERSION=v3.6-24V` and verifies the `11.0f` voltage-divider constant (`0x3c113333`) directly in the compiled ELF.

## Current status

- [x] Reverse-engineered `odrive/firmware-axis-56.bin` (version, UART4 baud rate, full command jump table, Sector 11 NVM, 64-bit serial lock)
- [x] Audited all three boards' wiring, phase colors, power stage, and `AS5047P` encoder hardware
- [x] Built local tooling: firmware patcher, NVM dump auditor, unified config generator, zero-`tup` ARM cross-compiler for `0.5.6` `v3.6-24V`, Track A `0.4.8` configurator, live USB & Ethernet probes, safe UDP/serial tester
- [x] Probed all 3 boards live (`20.4-21.4 V` bus healthy; all 3 turned out to be on mainline `0.5.6`, making the Oct 2023 ST-Link dump the only surviving copy of Insecta `0.4.8-dev`)
- [x] Flashed all 3 boards to unlocked Insecta `0.4.8-dev` (`12 d0 -> 12 e0`) over USB DFU and verified live on silicon (`C 8 0` / `C 8 1` answered on Boards 1-2 and 3-4 despite different STM32 serials)
- [x] Unified configs (`drive_id` `120`/`121`/`122`, `trav_upper_lim = 140000`, `vel_limit = 204800`) and verified index-search + closed-loop hold with zero errors on **5 of 6 axes** (Axes 1-5)
- [x] Diffed `firmware-axis-56.bin` function-by-function against stock ODrive `fw-v0.4.8` ([insecta-vs-stock-odrive-0.4.8.md](kb/firmware/insecta-vs-stock-odrive-0.4.8.md)), documented 5 firmware bugs, and hardened the local Mission Control GUI (`gui/`) + stateful safety fuzzer (`tests/test_gui_safety.py`) around them
- [x] Calibrated Axis 6 horizontally (`14.3 s`, `offset = -3638` exact match to 2023 NVM, `R = 0.02953 Ohm`, `L = 86.28 uH`), ran the first synchronized 5-leg `P3` lift (`pos = 70000`) & `P2` park over Ethernet (`en6`), and isolated Axis 6's Phase B-C short (`10.5 mOhm` loop fit, `~2.5-4.5 mOhm` external) to its external path via an `M0 <-> M1` plug swap test (proving Board 5-6 `M0` & `M1` 100% healthy)
- [x] Confirmed the PSU Ethernet bridge is a transparent **`USR-TCP232-T2`** (zero MCU translator) and updated `gui/server.py`, `tools/udp_rig_test.py`, `build/profiles/DragonFly-TrackA-Safe.Mover`, and `tests/test_gui_safety.py` to send native `G 0 100 ...` + atomic 6-line `A 1..6` batches with `A -> P0` unlatch and macOS `IP_BOUND_IF` (`en6`) pinning
- [ ] Finish isolating/repairing Axis 6's Phase B-C short (yellow **Amass `MT60`** plug missing Y-divider cap with paper-thin bare solder cups, Dec 22 teardown `photos/15..20`), clean motor rust/crust & insulate bare motor phase tabs, and insulate exposed bare-copper UART4 splices (Boards 3-4, 5-6, and `USR-TCP232-T2` JST plug)
- [ ] Test live UDP Heave/waves over the transparent `USR-TCP232-T2` bridge, re-enable Axis 6 startup, and run full 6-DOF motion + FlyPT Mover verification

Full bench-by-bench record in **[DEVICE_LOG.md](DEVICE_LOG.md)**.

## Repository layout

| Path | Contents |
|---|---|
| [TIMELINE.md](TIMELINE.md) | Chronological story of the build, failures, dead ends, and reverse engineering (2019-2026) |
| [DEVICE_LOG.md](DEVICE_LOG.md) | Timestamped log of every live read, DFU flash, config write, and verification on the rig |
| [gui/](gui/) | **Dragonfly Mission Control** local web GUI (`python3 gui/server.py`) - 3D hexapod visualizer, all Insecta `0.4.8-dev` controls (`P0`-`P3`, `A`, `G`, `T 48`/`T 100`, `E2`, `C 8`, `x`), Axis 6 hand-spin encoder monitor + calibration wizard, and FlyPT Mover UDP safety proxy |
| [tests/](tests/) | Zero-dependency stateful safety fuzzer, mock UDP/PTY CDC hardware regression suite, and CLI tool tests (`python3 -m unittest tests/test_gui_safety.py tests/test_tools.py`) |
| [kb/index.md](kb/index.md) | Structured technical knowledge base (hardware, [E-stop design](kb/hardware/e-stop-design.md), [Insecta vs stock 0.4.8 firmware diff](kb/firmware/insecta-vs-stock-odrive-0.4.8.md), protocols, calibration) |
| [plans/README.md](plans/README.md) | Phased revival plans, safety gates, and bench checklists |
| [tools/](tools/) | Python scripts for patching, auditing dumps, cross-compiling `0.5.6` `v3.6-24V`, probing live ODrives, and UDP/serial testing |
| [build/](build/) | Ready-to-flash Track A / Track B `.bin`/`.hex` firmware images and unified JSON configs |
| [DragonFly_Info base/](DragonFly_Info%20base/) | Original Insecta layout diagrams (`Base.png`, `Platform.png`), input protocol spec, and FlyPT Mover profile |
| [photos/](photos/) | EXIF-stripped hardware and teardown photography (2023-2026) |

## Safety notes if you are working on your own rig

- Disconnect actuators and lay them horizontal before running `AXIS_STATE_FULL_CALIBRATION_SEQUENCE`. `15 mm` pitch ballscrews back-drive under gravity and the upper platform will drop if uncribbed.
- Never swap motor phase wires after saving `pre_calibrated = True`.
- Insecta's July 2021 calibration PDF has a copy-paste typo in steps 5c and 6c that sets `encoder.config.pre_calibrated = 1` twice instead of setting both `encoder.config.pre_calibrated` and `motor.config.pre_calibrated`. Use the corrected sequence in [kb/procedures/calibration-insecta-2021.md](kb/procedures/calibration-insecta-2021.md).
- Check the daisy-chained `GPIO1/GPIO2` UART4 splices above the ODrive PCBs and on the `USR-TCP232-T2` JST plug (right next to uninsulated AC spade lugs) for bare copper before powering motion.
