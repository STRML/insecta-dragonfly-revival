# Insecta Ecosystem: SimNerve, Thorax, Tarsus/Taurus & Community Alternatives

- **Provenance:** Collated from Hackaday.io (`177239-thorax-diy`), Reddit (`r/simracing`), YouTube (`@insectatech7539`), Granite Devices Community, Carbonite.co.za, and XSimulator.net.

---

## 1. SimNerve (`SimNERVE_UI.zip`)

- **Primary Source:** Jonathan Robson's Hackaday.io project **"Thorax - DIY"** (`https://hackaday.io/project/177239-thorax-diy`, launched February 1, 2021).
- **What it actually was:**
  - A **Windows PC-side "soft Force Feedback controller"** built on **vJoy** (`vJoySetup-2.2.1-signed.zip`, ~9.09 MB) + the free **SimNerve Desktop App** (`SimNERVE_UI.zip`, ~2.59 MB).
  - Instead of running a dedicated USB HID FFB microcontroller (like STM32/MMos), SimNerve processed DirectInput FFB and peripheral telemetry on the PC and streamed commands over USB (or an optional **Ethernet-to-UART converter**) to an ODrive running custom firmware.
  - Also designed to aggregate **button boxes, pedals, and shifters** under the SimNerve protocol.
- **Relation to Dragonfly:**
  - The Dragonfly motion simulator itself was typically driven by **FlyPT Mover** or **SimTools** rather than SimNerve, though both ecosystems shared Jonathan's exact **custom ODrive firmware + per-board hardware-serial lifetime licensing pattern** (`c8` → `D1 T999 0 <serial_number>`).
  - Notice that in `odrive/firmware-axis-56.bin`, the `C` and `D1 T1000` / `D1 T1001` / `D1 T1010` commands exist for a host configuration UI (consistent with Insecta's PC/Android configurator concept).
- **Surviving Files on Hackaday.io (`177239-thorax-diy`):**
  - `SimNERVE_UI.zip` (~2.59 MB)
  - `ODriveFirmware(48-56V).zip` (~311 kB — Thorax FFB fuzzy-logic PID firmware, serial-locked)
  - `vJoySetup-2.2.1-signed.zip` (~9.09 MB)
- **No GitHub Repositories:** Zero public GitHub repos or ODrive firmware forks exist for SimNerve or Insecta Tech.

---

## 2. Thorax Direct-Drive Wheelbases

- **Commercial / Prototype Variants Seen:**
  - **Thorax P2 / 2nd Gen (Dec 2020):** 10 Nm and 20 Nm Ethernet-connected wheelbases shown on `@insectatech7539` YouTube (*Thorax Crash 1*, *Melvin Drift Test*).
  - **Thorax 21 (Mar 2021):** Advertised on `r/simracing` (`m63djh` / `m6b89t`) as a **21 Nm** DD wheelbase around **$850 USD** (ZAR conversion); drew heavy skepticism due to 3D renders and sparse reviews.
  - **Delivered South African Units (Carbonite.co.za, 2025–2026):** Secondhand listings confirm real **8 Nm, 9 Nm, 21 Nm, and 30 Nm** Thorax units shipped locally in South Africa (e.g., 350 W 220–48 V PSU).
- **Thorax - DIY (Hackaday, Feb 2021):**
  - Official ODrive or AliExpress single-channel ODrive clone (passive brake resistor mandatory on clones) + 12V–48V 350W+ PSU + 130 mm industrial BLDC/servo motor (6 Nm @ 6 A continuous → ~20 Nm @ 22 A peak) + shielded cables + **EMI/RFI-filtered USB cable** (or Ethernet-to-UART).
  - Used custom fuzzy-logic PID ODrive firmware with the same **per-board hardware serial lock** found in Sam's Dragonfly firmware (`kb/firmware/serial-lock-and-cloning.md`).

---

## 3. Tarsus 2 / Tarsus 21 ("Taurus 21") Pedals

- **Correct Brand Name:** **Tarsus** (often misspelled "Taurus 21" on Reddit).
- **Tarsus 21 (2021–2022):** Marketed in two tiers — **eSports passive** and **SimuPro Active** (*"Follow the curve"*), advertised with dual 16 kg "lite" and 60 kg "heavy" brake modes (noted on Granite Devices Community in Dec 2022 during the Simucube ActivePedal announcement).
- **Tarsus 2:** Physical pedal set observed trading secondhand on Carbonite.co.za bundled with a Thorax 30 Nm wheelbase (July 2026).

---

## 4. Modern Community Alternatives for ODrive 6DOF Rigs

Because Insecta Tech is defunct, the XSimulator community converged on two open/active replacements for ODrive v3.6 6DOF rigs:

1. **Stock / Lightly-Patched ODrive `fw-v0.5.6` + FlyPT Mover `3.6+/3.7+` (Turns Output) + `USR-TCP232-T2` Ethernet-to-Serial:**
   - Pioneered by **`PeterW`** (stock `0.5.4` + Mover `3.6.0`), **`EricSteijlen`**, and **`chiarelloa`** (XSimulator thread `19828`, Jan 2026 — adds `trav_lower_lim`/`trav_upper_lim` and startup-on-endstop homing fix to `0.5.6`, archived in `odrive/wip-6dof-odrive-firmware.zip`).
2. **WYBO Controller (`Will974` / `wybosimu.com`):**
   - Raspberry Pi–based Ethernet/Wi-Fi-to-USB bridge with a web UI built specifically by `Will974` (an Insecta firmware user himself) to let ODrive / ODESC / MKS XDrive rigs run **stock official ODrive firmware** with FlyPT Mover, SimTools, or SimHub.
