# Migration Paths: Insecta `0.4.8-dev` vs. Open-Source ODrive `0.5.4` / `0.5.6`

Sam now has **three distinct, viable technical paths** to get all 6 actuators working cleanly. This document compares them and highlights critical hardware safety traps.

---

## CRITICAL SAFETY WARNING: `24V` vs. `56V` Firmware Builds

- Sam's Dragonfly uses **`ODrive v3.6-24V`** hardware (verified by silkscreen `24V ODRIVE V3.6` in `photos/06-toroidal-psu-and-bridge-2023.jpg` and overvoltage trip `25.0–25.92V`).
- The precompiled `.hex` and `.dfu` files inside `odrive/wip-6dof-odrive-firmware.zip` (`ODriveFirmware-0.5.6-homing-trav-limit.hex` / `.dfu`) were built with:
  ```ini
  CONFIG_BOARD_VERSION=v3.6-56V
  ```
- **DO NOT flash those precompiled `.hex`/`.dfu` files directly onto Sam's 24V boards!** The DC bus voltage divider resistors differ between `v3.6-24V` and `v3.6-56V`, so 56V firmware misreads `vbus_voltage` and breaks overvoltage/brake-resistor protection.
- However, the zip includes the complete source tarball (`ODriveFirmware-0.5.6-MODIFIED-SRC.tar.gz`), which can be cleanly recompiled for **`CONFIG_BOARD_VERSION=v3.6-24V`**.

---

## Comparison of the Three Recovery Paths

### Path 1: Restore Patched Insecta `0.4.8-dev` Firmware (Fastest Return to Original Rig)
- **What it is:** Strip NVM (`0x000000`–`0x02d5ff`) from `odrive/firmware-axis-56.bin`, patch the 1-byte serial-lock branch at `0x02181a` (`12 d0` → `12 e0`) or update the 8-byte serial at `0x0219a0`, flash to the wiped board(s), and fix the misconfigured `drive_id` / `trav_upper_lim` / `vel_limit` across all three boards.
- **Pros:**
  - Zero rewiring — keeps the built-in PSU housing transparent **`USR-TCP232-T2`** UDP bridge (`255.255.255.255:20108`), `P3`/`P2` lift/park, automatic 24 s boot bottom-deadstop stall homing (no physical endstop switches needed!), and **`build/profiles/DragonFly-TrackA-Safe.Mover`** (native `G 0 100` + 6-line `A 1..6`; original `DragonFly.Mover`'s 14-arg `A` line is silently dropped by `USR-TCP232-T2`).
  - Keeps Insecta's dynamic duty-cycle current limiter (`40A` cont / `70A` peak) and soft travel limits (`trav_upper_lim`).
- **Cons:**
  - Remains on an unmaintained 2019-era ODrive `0.4.8-dev` closed binary fork.
  - Community builders (`chiarelloa`, `Batty`) reported that Insecta/SilentChill firmware can freeze under 2 ms serial streaming; requires moderate interval (`5 ms` in `DragonFly.Mover`).

### Path 2: PeterW's "Project Phoenix" — Stock ODrive `0.5.4` + FlyPT Mover `3.6.0+`
- **What it is:** Flash official `ODriveFirmware_v3.6-24V` (`0.5.4` or `0.5.6`), load PeterW's adapted `my_config.json`, connect 3 USB/serial cables directly from PC to the 3 ODrives (`COM3`, `COM4`, `COM6` @ 115200 baud), and run PeterW FlyPT 3.6.0 Beta native-ODrive profile sending native ASCII `p 0 <TAxisXa>` / `p 1 <TAxisYa>` commands in floating-point Turns.
- **Pros:**
  - 100% official open-source ODrive firmware, debuggable via `odrivetool`, supported by modern FlyPT Mover (3.6+/3.7+).
  - Bypasses Insecta's shared `460,800`-baud `UART4` daisy-chain (single `USR-TCP232-T2`) in favor of independent per-board channels.
- **Cons:**
  - **No built-in homing or soft travel limits in stock 0.5.4/0.5.6!** Every power-on sets current position = 0, so actuators MUST be fully retracted before power-on, and Mover alone protects against over-travel.
  - Requires calibrating all 6 actuators disconnected & horizontal + manual PID tuning (`pos_gain`, `vel_gain`, `vel_integrator_gain`) for the high-current 15 mm-pitch ballscrews.
  - Direct USB to 3 ODrives can suffer from EMI dropouts without USB isolators or Ethernet-to-UART (`USR-TCP232-T2`) converters.

### Path 3: Recompiled Community `0.5.6` Fork (`wip-6dof-odrive-firmware.zip`, Rebuilt for `v3.6-24V`) — Recommended Long-Term Open-Source Path
- **What it is:** Take `ODriveFirmware-0.5.6-MODIFIED-SRC.tar.gz` (from `chiarelloa`'s XSimulator thread 19828, Jan 2026), change `tup.config` to `CONFIG_BOARD_VERSION=v3.6-24V`, recompile, and flash to all three boards.
- **Exact C++ Modifications in `ODriveFirmware-0.5.6-MODIFIED-SRC.tar.gz` (Seen):**
  1. **`MotorControl/controller.hpp` & `odrive-interface.yaml`:** Adds `trav_lower_lim` (default `0.0` turns) and `trav_upper_lim` (default `45.0` turns) to `Controller::Config_t`.
  2. **`communication/ascii_protocol.cpp` (lines 145–150):** Clamps every incoming ASCII `p <motor> <pos>` command to `[trav_lower_lim, trav_upper_lim]` in firmware — restoring firmware-level crash protection!
     - *For Sam's 15 mm-pitch Dragonfly:* `140,000 counts / 4096 CPR = 34.18 turns` (~512.7 mm stroke). So `trav_upper_lim` should be set to **`~34.0`** (NOT `45.0`, which was for `chiarelloa`'s 10 mm-pitch 450 mm actuator!).
  3. **`MotorControl/axis.cpp` (line 157):** Changes min-endstop fault check to require `&& homing_.is_homed`, allowing clean startup homing even when the rig powers on resting on a bottom endstop switch.
- **Note on Homing without Endstops:** Sam's Dragonfly actuators do not have physical optical endstops installed (`min_endstop.enabled = false` in PeterW's config). If using Path 3 without adding endstop switches, set `startup_homing = false` (rely on full-retracted power-on like Path 2) — OR optionally add a simple deadstop-current homing routine / physical optical endstops later.
- **Note on `odrive-config-*.json` in the WIP zip:** Those JSONs are for `chiarelloa`'s **7-pole-pair, 8192-CPR, 48V, 10 mm-pitch** build — **do NOT load them onto Sam's rig**. Use Sam's motor/encoder parameters (`pole_pairs = 4`, `cpr = 4096`, `24V` limits, `15 mm` pitch) from `my_config.json`.
- **Bonus:** Using `USR-TCP232-T2` Ethernet-to-Serial modules (as `chiarelloa` did, and as Sam's PSU housing already contains one `USR-TCP232-T2`!) eliminates ODrive USB EMI freezes.
