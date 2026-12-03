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

## Tool 2: `tools/audit_board_dumps.py` (Phase 0 Binary & NVM Comparator)

**Purpose:** Once Boards 1–2 and 3–4 are dumped via `st-flash read`, automatically:
1. Byte-diff the code region (`0x000000`–`0x02d600`) across all 3 boards to prove the ONLY difference is the 8-byte serial at `0x0219a0`.
2. Decode the latest Sector 10/11 NVM record from each dump into a clean JSON/table (including `drive_id`, `trav_upper_lim`, `encoder.offset`, `motor R/L`, `vel_limit`).

---

## Tool 3: `tools/generate_insecta_configs.py` (Track A Unified Config Generator)

**Purpose:** Generate clean, diffable JSON configs for Boards 1–2, 3–4, and 5–6:
- Sets uniform `trav_upper_lim`, `vel_limit`, `vel_ramp_rate`, `current_cont/peak`, `current_max = 75.0`, `rpm_gain`, `dc_bus_overvoltage_trip_level = 25.92`.
- Sets per-board `drive_id` (`120`, `121`, `122`).
- Supports `--bench-safe` flag (caps `vel_limit` and `current_lim` low for initial Gate 2/3 testing) and `--preserve-calibration <json>` (retains existing motor R/L & encoder offsets for untouched boards).

---

## Tool 4: `tools/udp_rig_test.py` (Safe Interactive UDP & Serial Bench Tester)

**Purpose:** Send single, explicit, rate-limited commands without launching full FlyPT Mover:
- **Track A UDP mode (`255.255.255.255:20108`):** `p3`, `p2`, `center` (all 6 axes `32767` with conservative tuning `50 50 50 50 0 50`), single-axis nudge (`--axis 5 --delta +1000`), and instant `Ctrl-C` → sends `P2\r` park!
- **Track A USB CDC / UART mode (`460800` baud):** Send `c8` (read serial), `C 0 1` (read telemetry), `x 0 <pos> 500` (gentle single-motor bench test).
- **Track B native ODrive ASCII mode (`115200` baud):** Send `r vbus_voltage`, `r axis0.error`, and clamped `p 0 <turns>` steps with hard software ceiling check (`<= 34.0` turns).

---

## Tool 5: `tools/build_odrive_056_24v.py` (Track B Reproducible `v3.6-24V` Firmware Builder)

**Purpose:** Standalone, zero-`tup` Python builder that unpacks `ODriveFirmware-0.5.6-MODIFIED-SRC.tar.gz`, compiles all 95 translation units in parallel with `arm-none-eabi-gcc`/`g++` using `-DHW_VERSION_MAJOR=3 -DHW_VERSION_MINOR=6 -DHW_VERSION_VOLTAGE=24`, sets default `trav_upper_lim = 34.0f` (510 mm @ 15 mm pitch), and **fails the build** if `vbus_sense_adc_cb` in the output ELF does not match `v3.6-24V`'s `11.0f` voltage-divider constant (`0x3c113333`) — making it impossible to accidentally flash a `56V` build!
