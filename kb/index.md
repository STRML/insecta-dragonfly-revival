# Insecta Dragonfly Knowledge Base (`kb/`)

Structured, leaf-noded technical archive for this **Insecta Tech Dragonfly** 6-DOF motion simulator (ordered September 2019, delivered ~2021).

---

## History & Ecosystem
- [timeline.md](./history/timeline.md) — End-to-end chronology (2016–2026): pre-launch, 2019 order, 2020 planned redesign, 2021 delivery, firmware loss, Project Phoenix, and 2026 firmware reverse engineering
- [company-robson-cnc-insecta.md](./history/company-robson-cnc-insecta.md) — Jonathan Robson, Robson CNC (Pretoria), `insecta.tech`, aliases (`RobsonSwiss`, `The Roach`), closure status, and search disambiguation
- [ecosystem-simnerve-thorax-taurus.md](./history/ecosystem-simnerve-thorax-taurus.md) — SimNerve (`SimNERVE_UI.zip`), Thorax DD wheelbases, Tarsus/Taurus pedals, and modern community replacements (`WYBO Controller`, `chiarelloa` 0.5.6 fork)

## Hardware
- [platform-overview.md](./hardware/platform-overview.md) — Dragonfly 6-DOF Stewart platform layout (`Base.png`, `Platform.png`), axis numbering, and FlyPT Mover hexapod geometry
- [actuators-and-motors.md](./hardware/actuators-and-motors.md) — Direct-drive 15 mm-pitch ballscrew actuators, 4 pole-pair BLDC motors, 4096 CPR encoders, and 2020 planned vs. shipped design
- [electronics-and-power.md](./hardware/electronics-and-power.md) — Central electronics bay (`photos/05..11*.jpg`), custom toroidal PSU + rectifier banks, 3× `ODrive v3.6 24V`, brake resistors, `USR-TCP232-T2` bridge, and axis wiring map
- [board-inventory-and-configs.md](./hardware/board-inventory-and-configs.md) — Side-by-side audit of Boards 1–2, 3–4, and 5–6 (including recovered Sector 11 NVM) and forensic root causes of actuator lag and uneven lifting
- [e-stop-design.md](./hardware/e-stop-design.md) — Fail-safe hardware E-stop design (reusing a Fanatec Podium Kill Switch via 24V DC AC contactor vs. inline mains E-stop box, plus why never to break the DC bus)

## Firmware & Protocols
- [insecta-vs-stock-odrive-0.4.8.md](./firmware/insecta-vs-stock-odrive-0.4.8.md) — Address-verified binary diff against stock ODrive `fw-v0.4.8` (`vdiv` velocity inversion bug, `P 3` sign bug, dead overvoltage fault, 150 ms `charge_pump` watchdog, 24 s auto-homing, `P 1` vel_limit crush)
- [insecta-odrive-0.4.8-analysis.md](./firmware/insecta-odrive-0.4.8-analysis.md) — Complete reverse engineering of `odrive/firmware-axis-56.bin` (ODrive `0.4.8-dev`, 460800 baud UART4, custom controller structs, recovered Axis 5–6 NVM)
- [serial-lock-and-cloning.md](./firmware/serial-lock-and-cloning.md) — Exact ARM disassembly of the 64-bit STM32 serial-number lock (`0x0000207835843056` at `0x0219a0` / `beq` at `0x02181a`) and exact patching/cloning procedure
- [protocol-udp-and-uart.md](./firmware/protocol-udp-and-uart.md) — End-to-end protocol reference: PC UDP port `20108` → confirmed transparent `USR-TCP232-T2` → ODrive `UART4` (`460,800` baud) native ASCII (`G 0 100`, `P3`/`P2`/`P0`, `A 1..6`, `T`, `E`, `C`, `x`, `c8`, `D1 T999/1000/1001/1010`)
- [migration-stock-0.5.x-and-wip-6dof.md](./firmware/migration-stock-0.5.x-and-wip-6dof.md) — Comparison of all 3 recovery paths (patched Insecta `0.4.8-dev` vs. PeterW stock `0.5.4` vs. recompiled community `0.5.6` fork) + **CRITICAL 24V vs. 56V firmware warning**

## Procedures & Profiles
- [calibration-insecta-2021.md](./procedures/calibration-insecta-2021.md) — July 2021 Insecta actuator calibration manual (transcribed with the copy-paste `encoder` → `motor` bug fixed)
- [setup-native-odrive-3.6-peterw.md](./procedures/setup-native-odrive-3.6-peterw.md) — PeterW's "Project Phoenix" stock ODrive 3.6 setup manual + PID tuning guide for 15 mm ballscrews
- [flypt-mover-profiles.md](./procedures/flypt-mover-profiles.md) — Comparison of `DragonFly.Mover` (3.5.3 UDP) vs. native ODrive 3.6.0 Beta FlyPT Mover profiles

## Communications & External Research
- [correspondence-technical-summary.md](./communications/correspondence-technical-summary.md) - Redacted technical summary of 2020-2024 vendor emails and XSimulator community findings
- [community-threads-summary.md](./communications/community-threads-summary.md) - Collated public threads from XSimulator, ODrive Discourse, Hackaday, Reddit, YouTube, Granite Devices, and Carbonite
