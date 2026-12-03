# Hardware bring-up & device action log

Chronological log of every live read, flash, config change, and test performed on the physical Insecta Dragonfly hardware. Updated after every action on the rig.

---

## Hardware board map (confirmed live Dec 2, 2026)

| Board | Physical arm | Phase wires | STM32 serial (hex) | STM32 serial (dec) | Target `drive_id` |
|---|---|---|---|---|---|
| **Board 1-2** | Rear / AC power inlet | Yellow/Green | `0x0000205135853056` | `35533162360918` | `120` |
| **Board 3-4** | Front-Right | Blue | `0x0000207c35853056` | `35717845954646` | `121` |
| **Board 5-6** | Front-Left (Axis 6 detached) | Brown | `0x0000207835843056` | `35700666019926` | `122` |

---

## Session 1 - December 2, 2026

### 22:00 EST - Rig powered ON; initial USB probe on Board 5-6 + Ethernet check
- **Action:** Read-only `tools/probe_odrive.py` over USB (`odrive` Python v0.6.7) and `ifconfig en6` + `tools/probe_eth_bridge.py --send-c8`.
- **Result on Board 5-6 (`0x0000207835843056`):**
  - `hw_version`: `v3.6-24V`
  - `fw_version`: `0.5.6` (`unreleased=0`, mainline firmware from an earlier recovery attempt)
  - `vbus_voltage`: `20.968 V` (`brake_res = 0.47 Ohm`, `ov_trip_level = 30.0 V`)
  - `axis0` (Axis 5, attached): `state = 8` (`CLOSED_LOOP_CONTROL`), `error = 0x0`, `calibrated = True`, `R = 0.03087 Ohm`, `L = 89.12 uH`, `cpr = 4096`, `offset = 4074` (matches 2023 Sector 11 NVM `4077`)
  - `axis1` (Axis 6, detached actuator, `AS5047P` endcap off): `state = 1` (`IDLE`), `axis.error = 0x1`, `pre_cal = False`, placeholder `L = 26.3 uH`, `offset = -5179`
- **Result on Ethernet (`en6`):**
  - Physical link UP (`status: active`, link-local `169.254.104.173`), green LEDs visible on Ethernet bridge PCB inside central bay.
  - No reply to USR-IOT UDP discovery (`1901`/`48899`) or `c8\r` (`20108`) from `169.254.104.173` (expected if bridge has a static IP on another subnet and/or because all 3 ODrives were running mainline `0.5.6` instead of `460800`-baud Insecta `0.4.8-dev`).
- **Actuator motion:** None.

### 22:44 EST - USB moved CCW to Board 3-4 (blue phase wires)
- **Action:** Read-only `tools/probe_odrive.py` over USB.
- **Result on Board 3-4 (`0x0000207c35853056`):**
  - `hw_version`: `v3.6-24V`
  - `fw_version`: `0.5.6` (`unreleased=0`)
  - `vbus_voltage`: `19.595 V` (re-read `20.410 V` at 22:59 EST)
  - `axis0` (Axis 3): `state = 8` (`CLOSED_LOOP_CONTROL`), `error = 0x0`, `R = 0.03154 Ohm`, `L = 89.55 uH`, `offset = 3729` (archived `axis3-4.json`: `3733`)
  - `axis1` (Axis 4): `state = 8` (`CLOSED_LOOP_CONTROL`), `error = 0x0`, `R = 0.03005 Ohm`, `L = 85.84 uH`, `offset = -4008` (archived `axis3-4.json`: `-4014`)
- **Actuator motion:** None.

### 23:07 EST - USB moved CCW to Board 1-2 (yellow/green phase wires, AC inlet arm)
- **Action:** Read-only `tools/probe_odrive.py` over USB.
- **Result on Board 1-2 (`0x0000205135853056`):**
  - `hw_version`: `v3.6-24V`
  - `fw_version`: `0.5.6` (`unreleased=0`)
  - `vbus_voltage`: `21.243 V`
  - `axis0` (Axis 1): `state = 1` (`IDLE`), `axis.error = 0x40` (`MOTOR_FAILED`), `motor.error = 0x4000000` (`UNKNOWN_PHASE_ESTIMATE`), `motor.pre_cal = True` (`R = 0.03206 Ohm`, `L = 89.61 uH`), `encoder.pre_cal = False` (`offset = 4179`; archived `axis1-2.json`: `-1539`)
  - `axis1` (Axis 2): `state = 8` (`CLOSED_LOOP_CONTROL`), `error = 0x0`, `R = 0.03084 Ohm`, `L = 87.70 uH`, `offset = -3674` (exact match to archived `axis1-2.json`: `-3674`)
- **Actuator motion:** None.

### 23:10-23:15 EST - Flashed Track A unlocked Insecta `0.4.8-dev` onto Board 1-2 via USB DFU
- **Decision:** Track A chosen (keep single Ethernet-to-UART4 bridge instead of running 3x USB).
- **Pre-flash safety:** Set `odrv0.axis0.requested_state = 1` and `odrv0.axis1.requested_state = 1` (`AXIS_STATE_IDLE`), then called `odrv0.enter_dfu_mode()`.
- **DFU flash command:**
  ```sh
  dfu-util -d 0483:df11 -S 205135853056 -a 0 -s 0x08000000:leave \
    -D build/insecta-0.4.8/insecta-0.4.8-unlocked-no-nvm.bin
  ```
- **Result:**
  - Erased and flashed `185,856` bytes cleanly (`0x08000000`..`0x0802d5ff`); left DFU cleanly (`dfuMANIFEST`).
  - Board immediately re-enumerated over USB as **`ODrive 3_5 CDC Interface`** (`0x1209:0x0d32`, serial `205135853056`, TTY `/dev/cu.usbmodem2051358530561`) - confirming Insecta `0.4.8-dev` booted cleanly.
  - Sent read-only `c8\r` over `/dev/cu.usbmodem2051358530561` -> replied **`D1 T999 0 35533162360918\r\n`**.
  - Sent read-only `C 8 0\r` and `C 8 1\r` (which are **blocked** by the stock serial lock on any board other than `0x0000207835843056`) -> BOTH replied **`D1 T1001 0 4 4096 0 1 25 15 70 1.25 30 150 0 0 0 600`**!
    - **LIVE HARDWARE PROOF:** The 1-byte serial-lock bypass (`0x02181a: 12 d0 -> 12 e0`) works on real silicon on a completely different board (`0x0000205135853056`), and Insecta `0.4.8-dev`'s baked-in factory defaults (`4` pole pairs, `4096` CPR, `15 mm` pitch, `70 A`, `30 A` deadstop, `150` lift, `600 mm` stroke, all `pre_cal = 0`) loaded cleanly.
  - Noted: `odrive` Python v0.6.7 timed out on `0.4.8-dev` (legacy Fibre protocol v0.1 requires legacy `odrive` Python `0.4.12` / `0.5.1` for USB config restore).
- **Actuator motion:** None (NVM invalidated by `0.5.6` -> `0.4.8` schema mismatch; booted silently in `IDLE`).

### 23:33-23:35 EST - Loaded & verified unified Track A config on Board 1-2 (idle-boot safe)
- **Tool:** `tools/track_a_configure.py --board 12 --config build/configs/track-a-insecta-0.4.8/board12-unified.json --safe-idle-boot --save` (via legacy `odrive==0.4.12` Fibre v0.1).
- **Note:** First attempt skipped save because `axis1` held stale `err=0x1` (`ERROR_INVALID_STATE`) and Fibre timed out before reboot. Clearing axis errors and adding a 2.5 s flash-write pause before `reboot()` resolved it cleanly (`save_configuration()` returned with no error).
- **Persisted NVM readback after reboot (`user_config_loaded = True`, zero errors):**
  - `hw / fw`: `v3.6-24V / 0.4.8 (unrel=1)`, `vbus = 21.447 V`, `brake_res = 0.47 Ohm`, `ov_trip = 25.92 V`
  - `axis0` (Axis 1): `drive_id = 120`, `trav_upper_lim = 140000`, `vel_limit = 204800`, `Ilim = 70 A`, `motor.cal = True` (`R = 0.03275 Ohm`, `L = 91.66 uH`), `encoder.pre_cal = True` (`offset = -1539`), `startup_* = False`, `state = 1 (IDLE)`, `err = 0x0`
  - `axis1` (Axis 2): `drive_id = 120`, `trav_upper_lim = 140000`, `vel_limit = 204800`, `Ilim = 70 A`, `motor.cal = True` (`R = 0.03009 Ohm`, `L = 86.76 uH`), `encoder.pre_cal = True` (`offset = -3674`), `startup_* = False`, `state = 1 (IDLE)`, `err = 0x0`
- **Actuator motion:** None.
- **Pending on Board 1-2 before unplugging USB:** Run gentle index-search + closed-loop check (`<= 15 mm`) on `axis1` then `axis0`, then flip `startup_encoder_index_search = True` + `startup_closed_loop_control = True` and save.
