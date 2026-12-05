# Chronological Timeline: Sam's Insecta Dragonfly Saga (2016–2026)

A chronological record merging hardware/firmware findings, archive timestamps, and public community history.

---

## Pre-Order & Company Origins (2016–2019)
- **2016–2017:** Jonathan Robson (`RobsonSwiss`, Pretoria, South Africa) active on `opentrack`, `PSMoveService`, and vorpX forums; launches `insecta.tech` and posts *"Universal 6DoF Recessed Simulator"* (XSimulator thread `10080`, Jun 2017).
- **Jun 7, 2018:** Jonathan Robson joins Hackaday.io as *"Founder of Insecta Tech"*.
- **Jan 18, 2019:** `Red_shift` posts *"Review INSECTA TECH Dragonfly CV1.C Build"* (XSimulator thread `12943`) — early belt-driven Dragonfly prototype; confirms physical hardware exists, praises quietness, documents Jonathan fixing tube/gearbox binding with 1 mm spacer rings.
- **Jul 8–9, 2019:** Official YouTube channel `@insectatech7539` uploads *DragonFly Race Room* and *DragonFly Flight Bracket Video*.
- **Sep 2019:** **Sam orders an Insecta Dragonfly 6DOF motion simulator** (direct-drive ballscrew version with 3× ODrive v3.6 24V boards). Same month, `falkenfoxton97` and `IANFXUSA` document US Dragonfly orders on XSimulator.

## Build Delays, Planned Redesign & Delivery (2020–2021)
- **Feb 2020:** `"Insecta Tech - The Roach"` (Jonathan) posts FlyPT Mover `EMALP`/`EMAHP` washout filter recommendations on XSimulator Discord/forums.
- **Mar 27, 2020:** `SilentChill` publishes DIY 6DOF ODrive video tutorial referencing `insecta.tech` custom ODrive firmware/configs.
- **Jun 17, 2020:** Vendor progress update describes parallel actuator production, COVID air-freight delays, a promised Android configuration tablet, and a major planned electronics pivot (TI motor-control MCU, TI GaNFETs @ 50 kHz + LC sine filter, iC-Haus 22.7-bit hollow-shaft optical encoder, 20 mm pitch ballscrew). **None of this custom TI/iC-Haus hardware ever shipped on this rig.**
- **Dec 2020 – Mar 2021:** Insecta launches **Thorax** direct-drive wheelbases (`Thorax P2`, `Thorax 21`, `Thorax - DIY` on Hackaday Feb 1, 2021 with **SimNerve** desktop app + serial-locked ODrive firmware) and advertises **Tarsus 21** ("Taurus 21") active pedals.
- **~2021 (2 years after order):** The Dragonfly arrives at a US port with **zero notification** and **zero documentation/software**. Importing and clearing it takes **4 months**, with minor shipping damage, and the rig is assembled from reference photos alone. (`Will974` later noted this unit may have been **the last Dragonfly Insecta ever built**.)

## Troubleshooting, Firmware Loss & Jon's Disappearance (2023–2024)
- **Apr 23, 2023:** Vendor confirms UDP control with `P3` (startup/lift) and `P2` (stop/park) on port `20108`, promising to upload a FlyPT config.
- **Aug–Oct 2023:** Sam messages `Red_shift` and `Will974` on XSimulator seeking software/configs. Gets basic `DragonFly.Mover` (v3.5.3) lifting the rig inconsistently (some actuators lag or fail to rise). Discovers **one of the three ODrive 3.6 24V boards lost its firmware**.
- **Oct 15–16, 2023:** Sam backs up `odrive/axis1-2.json` and `odrive/axis3-4.json` via `odrivetool`, and uses ST-Link to dump **`odrive/firmware-axis-56.bin`** (`1 MB` full STM32F405 flash) from the Axis 5–6 ODrive. Also downloads stock ODrive `0.4.8`, `0.4.12`, and `0.5.6` reference binaries.
- **~Nov 2023:** Jonathan tells Sam he **lost the custom firmware source code**, claims day-by-day to be rewriting it, promises to send it "tomorrow" / "by the weekend," and then **permanently stops answering all emails**.
- **Feb 18, 2024:** Sam posts XSimulator thread **`18533`** (*"Reading back ODrive 3.6 24V Firmware"*) asking how to clone firmware from a working ODrive board.
- **Apr 28 – May 21, 2024:** XSimulator veteran **`PeterW`** (`Wickie`) volunteers to help for free, launching **"Project Phoenix"**:
  - Identifies the **15 mm ballscrew pitch**, **4 pole-pair motors**, and **4096 CPR encoders** from the JSON backups.
  - Produces a stock ODrive `0.5.4` JSON config (`my_config.json`), a FlyPT Mover `3.6.0 Beta` profile, and a setup/PID tuning guide (distilled in `kb/procedures/setup-native-odrive-3.6-peterw.md`).
- **Jun 23, 2024:** `Will974` confirms Insecta generated **board-specific firmwares** that cannot be reused across boards, and announces his **WYBO Controller** (`wybosimu.com`).

## Later Reflashing, Community 0.5.6 Fork & Firmware Breakthrough (2025–2026)
- **Nov 6–11, 2025:** `odrive/axis5-6.json` captured from Board 5–6 running stock `0.4.x` firmware (with `axis3-4.json` calibration values restored onto it); local docs updated.
- **Jan 23, 2026:** `chiarelloa` launches XSimulator thread **`19828`** (*"[WIP] 6DOF Odrive/BLDC CNC DIY build"*), releasing `ODriveFirmware-0.5.6-MODIFIED-SRC.tar.gz` — official ODrive `0.5.6` patched with `trav_lower_lim`/`trav_upper_lim` soft travel clamping and endstop-homing fix (built for `v3.6-56V`; requires rebuild for Sam's `v3.6-24V`).
- **Dec 2–3, 2026 (Reverse Engineering, Live Bring-Up & Firmware Diff):**
  - Forensic analysis of `odrive/firmware-axis-56.bin` reveals **Sam's Oct 16, 2023 ST-Link dump actually succeeded completely** — it contains the intact Insecta `0.4.8-dev` firmware (`0x000000`–`0x02d5ff`), the original Axis 5–6 NVM config (Sector 11), and the **exact 64-bit hardware serial lock** (`0x0000207835843056` at `0x0219a0`, checked at `0x02181a`) that prevented cloning to other boards.
  - Audit of all three boards reveals mismatched `drive_id` (`120` on both Board 1–2 and Board 3–4), `trav_upper_lim` (`140,000` vs `177,000`), and `vel_limit` (`204,800` vs `10,000`) — explaining the years of uneven lifting and lag.
  - Flashed all 3 boards over USB DFU to unlocked Track A `0.4.8-dev` (`12 d0 -> 12 e0`), unified configs (`drive_id = 120/121/122`, `trav_upper_lim = 140,000`, `vel_limit = 204,800`, `70 A`), and verified Axes 1–5 in closed-loop hold.
  - Diffed `firmware-axis-56.bin` function-by-function against stock ODrive `fw-v0.4.8` (`kb/firmware/insecta-vs-stock-odrive-0.4.8.md`), uncovering 5 firmware bugs (`vdiv.f32` `G` velocity inversion, `P 3` sign bug + `8–9 s` settling, dead overvoltage fault, `P 1` `vel_limit` crush, 150 ms `charge_pump` latch + 24 s boot auto-homing) and hardening `gui/server.py` + `tests/test_gui_safety.py` around all 5.
- **Dec 4–5, 2026 (Axis 6 Calibration, 5-Leg Ethernet Lift, Phase B–C Short Isolation & `USR-TCP232-T2` Confirmation):**
  - Calibrated Axis 6 horizontally (`14.3 s`, `0x0` errors, `R = 0.02953 Ω`, `L = 86.28 µH`, `offset = -3638` exact single-count match to 2023 NVM).
  - Isolated Board 5–6 USB freezes via DFU flash audit (`0` diffs), `Ia/Ib/Ic` sampling, and an `M0 ↔ M1` motor-plug swap test: Board 5–6 (`M0` & `M1`) is 100% healthy (`6.75/6.67/6.81 A` on `M1`), while Axis 6's external cable/plug/motor has a solid `~0.016 Ω` Phase B–C short (`9.51 / 31.49 / 32.43 A`).
  - Added macOS `IP_BOUND_IF` (`en6`) pinning and ran the first synchronized 5-leg `P3` lift (`pos = 70000`, `Iq = 2.91 A`, `29.9 °C`) and `P2` park (`pos = 41`) over Ethernet.
  - Close-up central-bay photos proved the green Ethernet bridge PCB is a **100% transparent `USR-TCP232-T2`** (zero MCU translator) and exposed a bare-copper UART4 splice next to AC spade lugs; updated `gui/server.py`, `tools/udp_rig_test.py`, `build/profiles/DragonFly-TrackA-Safe.Mover`, and `tests/test_gui_safety.py` to native `G 0 100` + atomic 6-line `A 1..6` UDP batches and `A -> P0` unlatch.
