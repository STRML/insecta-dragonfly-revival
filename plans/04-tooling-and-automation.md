# Local Tooling & Automation Plan (`tools/`)

Rather than doing error-prone hex editing, manual JSON tweaking, or blind serial typing by hand, we can build a small, deterministic Python/shell toolkit under `tools/` (outputting derived binaries/configs to `build/`, leaving original archival files untouched).

---

## Tool 1: `tools/patch_insecta_fw.py` (Track A Firmware Patcher & Verifier)

**Purpose:** Deterministically produce clean, NVM-stripped, unlocked (or per-board serial-patched) `0.4.8-dev` flash binaries from `odrive/firmware-axis-56.bin`.

**Built-in safety assertions:**
1. Verify exact SHA-256 of input `odrive/firmware-axis-56.bin`.
2. Slice strictly `0x000000`–`0x02d600` (185,856 bytes) — guarantees Sector 10 & 11 NVM from Board 5–6 is **never** included.
3. Assert bytes at `0x02181a` == `12 d0` (`beq.n 0x08021842`) and bytes at `0x0219a0` == `56 30 84 35 78 20 00 00` (`0x0000207835843056`).
4. Support two modes:
   - `--unlock`: patches `0x02181a` from `12 d0` → `12 e0` (`b.n 0x08021842`).
   - `--serial <hex_or_dec>`: leaves instructions untouched and patches the 8-byte `uint64_t` at `0x0219a0` to the target board's STM32 serial.
5. Automatically run `arm-none-eabi-objdump` on `0x08021808`–`0x08021828` of the output binary and assert the disassembled branch target matches `0x8021842`.

---

## Tool 2: `tools/audit_board_dumps.py` (Binary & Sector 11 NVM Auditor)

**Purpose:** Compare raw 1 MB STM32F405 dumps (`odrive/firmware-axis-56.bin` or future ST-Link/DFU readbacks):
1. Byte-diff the code region (`0x000000`–`0x02d600`) across dumps (e.g. verifying `0` diffs on Board 5–6's Dec 4 DFU readback or checking that only the 8-byte serial at `0x0219a0` differs between factory boards).
2. Decode the latest Sector 10/11 NVM record from a dump into a clean JSON/table (`drive_id`, `trav_upper_lim`, `encoder.offset`, `motor R/L`, `vel_limit`).

---

## Tool 3: `tools/generate_insecta_configs.py` (Track A Unified Config Generator)

**Purpose:** Generate clean, diffable JSON configs under `build/configs/track-a-insecta-0.4.8/` for Boards 1–2, 3–4, and 5–6:
- Sets uniform `trav_upper_lim = 140000`, `vel_limit = 204800`, `vel_ramp_rate = 460800`, `current_cont/peak = 40/70 A`, `current_lim = 70 A`, `rpm_gain`, `dc_bus_overvoltage_trip_level = 25.92 V` *(note: `current_max` is also aligned to `75.0` for cleanliness, though `0.4.8-dev` uses `current_lim` at `0x0800f2a0`)*.
- Sets per-board `drive_id` (`120`, `121`, `122`).
- Takes no flags. Each run writes the unified, bench-safe (low `vel_limit` and `current_lim` for Gate 2/3 testing), and uncalibrated variants. Boards 1–2 and 3–4 keep their own motor R/L and encoder offsets.
- Does **not** write `board56-axis5-calibrated.json`. Its `axis1` block still says `pre_calibrated = false`, `offset = 0`, so loading it erases Axis 6's calibrated offset (`-3638`).

---

## Tool 4: `tools/udp_rig_test.py` (Safe Interactive UDP & Serial Bench Tester)

**Purpose:** Send single, explicit, rate-limited commands without launching full FlyPT Mover:
- **Track A UDP mode (`255.255.255.255:20108` over transparent `USR-TCP232-T2`, supports `--iface en6` macOS `IP_BOUND_IF`):** `p3` (`G 0 100 40 50 50 0 100\rP3\r`), `p2`, `center` (six-axis `A 1..6` batch), and `nudge` (one `A <axis>` line; the other axes hold). `center` and `nudge` send `G 0` + `A` + `20 ms` + `P0`, then stream at `>= 5 ms`. Both need `--at-center`, because a parked rig would jump to mid-height. `p2` and `Ctrl-C` send `P2\r` 3 times. Supports `--dry-run` for zero-hardware wire verification.
- **Track A USB CDC / UART mode (`460800` baud):** `c8`, `c80` (`C 8 0`), `c81` (`C 8 1`), `c70` (`C 7 0`), `c71` (`C 7 1`), `p3`, `p2`, and `move` (uses native `G 0` + `A <axis> <u16>` + `P 0`, then repeats `A` for `--duration` seconds to keep the 150 ms latch open; it avoids `x` because firmware `x` at `0x0802169c` sets `vel_setpoint = 0` and cannot move the shaft).
- **Track B native ODrive ASCII mode (`115200` baud):** Send `r vbus_voltage`, `r axis0.error`, and clamped `p 0 <turns>` steps with hard software ceiling check (`<= 34.0` turns).

---

## Tool 5: `tools/build_odrive_056_24v.py` (Track B Reproducible `v3.6-24V` Firmware Builder)

**Purpose:** Standalone, zero-`tup` Python builder that unpacks `ODriveFirmware-0.5.6-MODIFIED-SRC.tar.gz`, compiles all 95 translation units in parallel with `arm-none-eabi-gcc`/`g++` using `-DHW_VERSION_MAJOR=3 -DHW_VERSION_MINOR=6 -DHW_VERSION_VOLTAGE=24`, sets default `trav_upper_lim = 34.0f` (510 mm @ 15 mm pitch), and **fails the build** if `vbus_sense_adc_cb` in the output ELF does not match `v3.6-24V`'s `11.0f` voltage-divider constant (`0x3c113333`) — making it impossible to accidentally flash a `56V` build!

---

## Tool 6: Live Bring-Up & Inspection Utilities (`probe_odrive.py`, `probe_eth_bridge.py`, `track_a_configure.py`)

- **`tools/probe_odrive.py`:** Read-only USB ODrive probe (serial, `hw_version`, `fw_version`, `vbus_voltage`, motor/encoder calibration, error dump).
- **`tools/probe_eth_bridge.py`:** Ethernet interface & UDP `20108` / USR-IOT discovery probe.
- **`tools/track_a_configure.py`:** Legacy Fibre v0.1 (`~/.cache/insecta/odrive04-venv`) configurator for Track A `0.4.8-dev` boards (`--safe-idle-boot`, `--test-index`, `--enable-startup`, `--save`). It refuses a config whose `drive_id` belongs to another board, reads every field back before saving and after reboot, and exits non-zero if anything differs.
