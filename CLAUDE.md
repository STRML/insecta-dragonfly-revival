# CLAUDE.md — Insecta Dragonfly Restoration Repo

## 1. Privacy & Publication Hygiene (MANDATORY)

- **NEVER commit personal/private data or unstripped EXIF/GPS photos.**
- All private local notes, raw unstripped media (`/img/`, `*.HEIC`, `*.MOV`, `*.MP4`, `*.3gp`), and local per-board flash backups (`odrive/backups/`) stay local-only.
- Any new photos added to `photos/` for public docs MUST be converted and stripped of all EXIF/GPS/XMP metadata (`magick <src> -auto-orient -resize 1600x1600\> -strip -quality 84 photos/<dst>.jpg`) and verified to contain zero `Exif` or `GPS` tags before committing.
- Never commit personal phone numbers, personal email addresses, home addresses, private cloud share links, or verbatim private DMs without consent.

---

## 2. Critical Hardware & Firmware Safety Rules

Never recommend or generate commands/binaries that violate these hardware invariants:

1. **Board Hardware Is `ODrive v3.6-24V` — NOT `48V` / `56V`!**
   - Verified directly from board silkscreen (`24V ODRIVE V3.6`, see `photos/06-toroidal-psu-and-bridge-2023.jpg` and `photos/08-board12-odrive-softstart-2026.jpg`) and overvoltage trip (`25.0–25.92 V`).
   - **NEVER flash the precompiled `.hex` or `.dfu` files from `odrive/wip-6dof-odrive-firmware.zip`** — they were built with `CONFIG_BOARD_VERSION=v3.6-56V`. Recompile from `ODriveFirmware-0.5.6-MODIFIED-SRC.tar.gz` with `CONFIG_BOARD_VERSION=v3.6-24V` before flashing.
   - **NEVER load `odrive-config-*.json` from `wip-6dof-odrive-firmware.zip`** onto Sam's rig (those are for 48V, 7-pole-pair, 8192-CPR, 10 mm-pitch hardware).
2. **Sam's Motor & Actuator Parameters:**
   - `pole_pairs = 4` (NOT 7)
   - `encoder.config.cpr = 4096` (NOT 8192), `use_index = True`
   - Ballscrew pitch = **`15.0 mm`** (high pitch → back-drives under gravity, high current up to 70 A peak, sensitive PID tuning!)
   - Soft travel limit = `140,000 counts` = **`34.18 turns`** (`~512.7 mm` at 15 mm pitch). On ODrive `0.5.6` (turns units), keep `trav_upper_lim <= 34.0` (NOT `45.0`).
   - **No physical endstop switches are installed** (`min_endstop.enabled = false`).
3. **Calibration Safety:**
   - Actuators MUST be **mechanically disconnected, horizontal, and extended ~10 cm** before running `AXIS_STATE_FULL_CALIBRATION_SEQUENCE`.
   - **NEVER swap the 3 motor phase wires** after saving `pre_calibrated = True` (causes instant runaway / MOSFET or brake resistor destruction).
   - **Note Jon's July 2021 PDF typo:** `reference/actuator-calibration-2021-07.pdf` steps 5c & 6c mistakenly say `encoder.config.pre_calibrated = 1` twice — you MUST set both `encoder.config.pre_calibrated = True` AND `motor.config.pre_calibrated = True`, and always enter `AXIS_STATE_IDLE` before `odrv0.save_configuration()`.
4. **Never Flash Raw 1 MB `firmware-axis-56.bin` Across Boards:**
   - Bytes `0x0c0000`–`0x0fffff` contain Board 5–6's NVM calibration (encoder offsets, motor R/L, `drive_id = 122`). Always strip to `0x000000`–`0x02d5ff` (185,856 bytes) before patching/flashing another board.

---

## 3. Verified Technical Reference (Quick Lookup for Agents)

### `odrive/firmware-axis-56.bin` (Insecta Custom ODrive `0.4.8-dev`)
- Verified 1,048,576-byte full STM32F405 flash dump (SHA-256 prefix `ab7ae98a67b75ed9`).
- **Code/rodata:** `0x000000`–`0x02d5ff` (185,856 bytes, loaded at `0x08000000`, `MSP=0x20020000`, `Reset_Handler=0x0800c79d`).
- **Base version:** `fw_version = 0.4.8` (`unreleased = 1`, bytes at `0x02a64f`–`0x02a652`).
- **UART4 baud rate & transparent Ethernet bridge:** `460800` (`MX_UART4_Init` at `0x08004b1c`). Confirmed by hardware inspection to use a **100% transparent `USR-TCP232-T2`** Ethernet-to-UART module (no MCU translator) — raw UDP `20108` bytes go straight to all 3 ODrives' `UART4`, so UDP commands MUST use native `G 0 100 ...`, `P3`/`P2`/`P0`, and `A 1 <u1>\r...A 6 <u6>\r` (NOT `DragonFly.Mover`'s 14-arg `A` line).
- **Serial-number lock (`ASCII_protocol_process_line` at `0x08021808`):**
  - Reads 64-bit `serial_number` from RAM `0x20001388` (populated from STM32 `UID_BASE` `0x1FFF7A10` at boot).
  - Compares against hardcoded `uint64_t` at file offset **`0x0219a0`**: `56 30 84 35 78 20 00 00` (`0x0000207835843056`).
  - Branch at file offset **`0x02181a`**: `12 d0` (`beq.n 0x08021842`). Patching to **`12 e0`** (`b.n 0x08021842`) removes the board lock completely; alternatively patch the 8 bytes at `0x0219a0` to the target board's `odrv0.serial_number`.
  - When locked, all ASCII commands except `c8` (`D1 T999 0 <serial_number>`) are silently dropped.
- **Axis Routing (`axis0.controller.config.drive_id`):**
  - `120` → `A 1` (axis0) & `A 2` (axis1)
  - `121` → `A 3` (axis0) & `A 4` (axis1) *(Note: `odrive/axis3-4.json` was erroneously set to `120`!)*
  - `122` → `A 5` (axis0) & `A 6` (axis1)
  - `1..6` → single-axis mode (`A <drive_id>` on axis0)
- **Custom UART ASCII Commands:** `A %u %f`, `P %u` (`0`=run, `1`=pause, `2`=park, `3`=lift to center), `G %u %f %f %f %f %f %f`, `T %u %f %f %f %f` (`T 48`=RPM, `T 100`=4× bump), `E%u %f` (`E2`=throttle `0..1`), `C %u %u ...`, `x %u %f %f`, `c8`.
- **Recovered Axis 5–6 Original NVM (Sector 11 `+0x1680`):**
  - `drive_id = 122`, `trav_upper_lim = 177000`, `vel_limit = 10000`, `axis0.encoder.offset = 4077`, `axis1.encoder.offset = -3638`, `axis0 R/L = 0.03147 Ω / 89.34 µH`, `axis1 R/L = 0.02930 Ω / 87.87 µH`.
- **5 Proven Insecta `0.4.8-dev` Firmware Bugs** (full disassembly in [`kb/firmware/insecta-vs-stock-odrive-0.4.8.md`](./kb/firmware/insecta-vs-stock-odrive-0.4.8.md)):
  1. `0x0802068a` (`G` `vdiv.f32` inversion): `vel_limit = (turns/60)/(vel_pct*0.01)*cpr` — `100` is slowest nominal (`204,800 counts/s`), `40` is 2.5× faster (`512,000`), `0` is `+Inf`. Always use `vel_pct = 100` (Track A safe `G`: `100 40 50 50 0 100`).
  2. `0x08010364` (`P 3` sign bug & timing): magnitude cap without copying sign drives UP if `P 3` is called while `pos > 1.2 * target`; `P 3` takes `8.03–8.94 s` (enforce `>= 10 s` lift lockout).
  3. `0x0800e2ec` (dead overvoltage fault & brake clamp): increments `undervolt_cnt` instead of `overvolt_cnt` so `AXIS_ERROR_DC_BUS_OVER_VOLTAGE` (`0x0004`) never trips; the active 80% brake clamp needs `(2/3)*(v_ov - v_init) >= 2.0 V`. The unified `v_ov = 25.92 V` meets that (margin `2.98 V` at a `21.447 V` bus); Board 1–2's old `25 V` might not.
  4. `0x080104b6` (`P 1` crushes `vel_limit`): `P 1` (Pause) decays `vel_limit *= 0.99` at 8 kHz to `~1980 counts/s`, and neither `P 0`, `P 2`, nor `P 3` restores it until `G` is re-sent.
  5. `0x08010434` / `0x0800e312` (`charge_pump` latch + 24 s boot homing): `150 ms` of UDP silence latches `hold_zero` (`vel = 0`; `A` cannot clear it — maintain `>= 15–20 Hz` keepalives while lifted). Clear it with `A` → 20 ms → `P 0`, with `P 3`, or with a second `P 2`. A lone `P 0`/`P 2` re-latches one tick later, so always send `P 2` 3×. Boot auto-runs `-2000 counts/s` bottom-deadstop homing at `t = 24 s` — wait `>= 25 s` after PSU power-on before commanding. `G` clamps `travel` to `[20, 100]`.

### Current Rig State & Local Tooling
- **Live Rig State:** All 3 `ODrive v3.6-24V` boards are flashed to Track A unlocked `0.4.8-dev` (`drive_id = 120 / 121 / 122`, unified `trav_upper_lim = 140000`, `vel_limit = 204800`, `Ipeak = 70 A`). **Axes 1–5** are calibrated, booting into `CLOSED_LOOP_CONTROL`, and verified lifting/parking together on **`P3` / `P2` over Ethernet (`en6`)** to dead center (`pos = 70000`). **Board 5–6 (`M0` and `M1`)** and all 6 `AS5047P` encoders (including Axis 6, calibrated with `offset = -3638`) are proven healthy. **Axis 6** is currently parked in `IDLE` (`startup_* = False`) with its 3-pin motor cable unplugged due to a proven `~0.016 Ω` Phase B–C short on Axis 6's cable/plug/motor side (moved from `M1` to `M0` in a motor-plug swap test). USB remains plugged into Board 5–6 (`0x0000207835843056`). See [`TODO.md`](./TODO.md) for the bringup queue.
- **Mission Control Web GUI:** `python3 gui/server.py` (localhost `:8765`, CSRF/Origin/Host hardened, Tabs: Rig Control, Insecta Tuning, Board 5–6 USB Calibration, Live Telemetry).
- **Legacy `odrive==0.4.12` Python Venv (macOS):** `DYLD_LIBRARY_PATH=/opt/homebrew/lib ~/.cache/insecta/odrive04-venv/bin/python3.11` (auto-detected by `gui/server.py`).
- **Rig height interlock (`gui/server.py`):** Per-board `down_at`, `crushed_by` (initialized fail-closed to `{b: {0}}`), and `lifted_by` track physical state independently of `"sim"` and survive E-STOP and transport switches. The server refuses `P 3`, travel changes, calibration, and bench moves until all three boards are proven down (via `c8`-verified / session-proven `P 2` descent or explicit `confirm_parked` while disarmed and not elevated/descending).
- **Safety, Kinematics, Frontend, Tool & Firmware-Sim Test Suite:** `PYTHONPATH=tests/hw_guard_site INSECTA_NO_HARDWARE=1 python3 -B -m unittest discover -s tests -p "test_*.py" -v` (process+child hardware guard, 3-board `0.4.8-dev` firmware simulator, loopback UDP + real PTY CDC stateful fuzzer, 6-DOF IK/FK kinematics, live Node runtime frontend tests, and CLI/config/firmware-builder tests).

### FlyPT Mover Geometry Warning
- `DragonFly_Info base/DragonFly.Mover` uses `L1=1030, L2=125, L3=125, L4=1030, Middle=1025, Range=200` (mm) over UDP `255.255.255.255:20108`.
- PeterW's stock ODrive 3.6.0 Beta Mover profile uses placeholder dimensions (`1500 / 105 / 105 / 1500 / 1150 / 430`) and pairs `(Axis6, Axis1)`, `(Axis2, Axis3)`, `(Axis4, Axis5)` — verify physical dimensions and COM-port axis pairing before powering on!

---

## 4. Knowledge Base Navigation & Conventions

- The authoritative structured knowledge base lives under **`kb/`**, indexed at **[kb/index.md](./kb/index.md)**.
- Step-by-step restoration & commissioning plans live under **`plans/`**, indexed at **[plans/README.md](./plans/README.md)**.
- Maintain **leaf-node hygiene**: keep each topic focused in its own file under `kb/{history,hardware,firmware,procedures,communications}/` and update `kb/index.md` whenever adding new nodes.
- When documenting reverse-engineering or hardware claims, clearly distinguish **verified/seen** (cite file/offset/photo/JSON key) from **inferred** or **unconfirmed**.
- Treat original archival files (`odrive/`, `DragonFly_Info base/`, `reference/`) as **read-only archival evidence** — do not overwrite originals; put derived/patched artifacts (e.g., patched `.bin` files or build scripts) in a clearly separated directory like `build/` or `tools/`.

---

## 5. Project Documentation Sync Skill (MANDATORY AFTER MILESTONES)

- **Always use the repo skill [`sync-project-docs`](./.agents/skills/sync-project-docs/SKILL.md)** (also symlinked at `.claude/skills/sync-project-docs/SKILL.md`, with complete file map and verification commands in [`REFERENCE.md`](./.agents/skills/sync-project-docs/REFERENCE.md)) after any major hardware bring-up milestone, firmware/protocol discovery, Mission Control GUI or CLI tool change, or whenever asked to update project docs, narrative, apps, and tests.
- Follow all 5 sync layers (`README`/`TIMELINE`/`DEVICE_LOG`/`TODO`/`CLAUDE` → `kb/` → `plans/` → `gui/`/`build/`/`tools/` → `tests/`) and run every verification gate in `REFERENCE.md` (stale-assumption grep, PII/EXIF check, em-dash check, markdown link check, AST/JS syntax checks, CLI dry-runs, and full `unittest discover -s tests`) before committing.
