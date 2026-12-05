# Hardcoded Serial-Number Lock & Firmware Cloning Analysis

- **Binary analyzed:** `odrive/firmware-axis-56.bin`
- **Status:** **Root cause verified directly in ARM Thumb-2 disassembly.**

---

## Why Cloning `firmware-axis-56.bin` Failed on Another ODrive Board

Other Dragonfly owners (`Will974`) confirmed that Insecta generated separate per-board firmware builds that would not work when flashed onto a different ODrive board.

And Jonathan Robson's Hackaday.io `Thorax - DIY` page similarly describes a per-board hardware-serial lifetime license mechanism.

Disassembly of `ASCII_protocol_process_line()` (`0x080217b0`) in `odrive/firmware-axis-56.bin` proves **exactly** how Insecta implemented this lock:

```arm
; 0x08021808 - ASCII_protocol_process_line()
08021808: ldr    r3, [pc, #412]    ; @ 0x080219a8 -> &serial_number (RAM 0x20001388)
0802180a: ldrd   r0, r1, [r3]      ; r1:r0 = board's 64-bit STM32 UID serial_number
0802180e: add    r3, pc, #400      ; r3 = 0x080219a0 (hardcoded 8-byte literal in flash)
08021810: ldrd   r2, r3, [r3]      ; r3:r2 = 0x0000207835843056
08021814: cmp    r1, r3            ; upper 32 bits match?
08021816: it     eq
08021818: cmpeq  r0, r2            ; lower 32 bits match?
0802181a: beq.n  0x8021842         ; MATCH -> dispatch ASCII command jump table
0802181c: ldrb.w r3, [sp, #4]      ; MISMATCH -> inspect cmd[0]
08021820: cmp    r3, #99           ; cmd[0] == 'c' (0x63)?
08021822: beq.w  0x8021994         ; allow 'c8' ONLY (replies "D1 T999 0 <serial_number>")
08021826: add    sp, #264          ; OTHERWISE SILENTLY DROP EVERY COMMAND!
08021828: ldmia.w sp!, {r4, r5, r6, r7, r8, pc}
```

### Key Facts Verified Across the Entire 1 MB Binary
1. **Hardcoded Board Serial Number** at file offset **`0x0219a0`** (8 bytes, little-endian `uint64_t`):
   - Raw bytes: `56 30 84 35 78 20 00 00`
   - Hex: **`0x0000207835843056`** (`207835843056`, decimal `35700665102422`)
   - This is the STM32F405 hardware serial number of Sam's **Axis 5–6** ODrive board.
2. **Only ONE lock check exists in the entire firmware.**
   - Every cross-reference to `UID_BASE` (`0x1FFF7A10/14/18`) occurs solely at boot (`0x0800433c`–`0x08004344`) to populate `serial_number` (`0x20001388`) and `serial_number_str` (`0x20001390`).
   - Every cross-reference to `serial_number` (`0x20001388`) in the entire image is accounted for:
     1. `0x08004348` — boot initialization from STM32 UID
     2. `0x0801a474` — Fibre property `odrv0.serial_number`
     3. `0x08021628` — `c8` command handler (`D1 T999 0 %.0f`, used by Jonathan to query a customer's board serial for licensing)
     4. `0x080219a8` — the single check in `ASCII_protocol_process_line()` shown above
3. **No flash CRC or integrity check** was found over `.text` around `0x0802181a` or `0x080219a0`.
4. **Why `odrivetool` still works even when locked:** USB Fibre native protocol is **not** blocked by the check — only the UART/USB ASCII motion command dispatcher is gated! That's why a cloned board appears alive in `odrivetool` yet silently ignores `P3`, `P2`, and `A` motion commands.

---

## How to Clone/Restore `firmware-axis-56.bin` to Any of Sam's 3 ODrive v3.6-24V Boards

> **Important:** Before deciding to restore Insecta's `0.4.8-dev` firmware vs. migrating all three boards to open-source ODrive `0.5.6`, weigh the pros and cons in [migration-stock-0.5.x-and-wip-6dof.md](./migration-stock-0.5.x-and-wip-6dof.md). Restoring Insecta's firmware keeps the existing UDP/bridge box working immediately with zero rewiring, whereas migrating to open-source `0.5.6` removes the black box permanently.

If restoring the Insecta `0.4.8-dev` firmware onto a wiped board:

1. **Strip the NVM sectors first:** Only use the firmware code region (`0x000000`–`0x02d5ff`, 185,856 bytes) — **do NOT flash Sectors 10 & 11 (`0x0c0000`–`0x0fffff`) from Board 5–6 onto another board**, because Sectors 10 & 11 contain Board 5–6's motor/encoder offsets and `drive_id = 122`.
2. **Resolve the serial-number check (either option works):**
   - **Option A (Target-board serial patch):** Read the target board's `odrv0.serial_number` via `odrivetool`, encode as 8-byte little-endian `uint64_t`, and write it to file offset `0x0219a0`.
   - **Option B (Universal unlock — 1-byte patch):** Change the 2-byte Thumb branch at file offset **`0x02181a`** from `12 d0` (`beq.n 0x08021842`) to **`12 e0`** (`b.n 0x08021842`, unconditional branch).
3. **Flash via USB DFU or ST-Link:** On a running ODrive board, enter USB DFU (`odrv0.enter_dfu_mode()`) and flash `dfu-util -d 0483:df11 -a 0 -s 0x08000000:leave -D build/insecta-0.4.8/insecta-0.4.8-unlocked-no-nvm.bin` (used on all 3 boards Dec 2–3, 2026); alternatively use ST-Link (`st-flash erase` + `st-flash write ... 0x08000000`).
4. **Restore config & set the correct `drive_id`:**
   - Board 1–2: `drive_id = 120` (Axes 1 & 2)
   - Board 3–4: `drive_id = 121` (Axes 3 & 4) — *Note: Oct 2023 backup `odrive/axis3-4.json` had `120` (fixed to `121` on Dec 2, 2026), see [board-inventory-and-configs.md](../hardware/board-inventory-and-configs.md)!*
   - Board 5–6: `drive_id = 122` (Axes 5 & 6)
5. **Calibrate disconnected actuators** (horizontal, extended ~10 cm), set BOTH `encoder.config.pre_calibrated = True` AND `motor.config.pre_calibrated = True`, then `odrv0.save_configuration()` in IDLE state.
