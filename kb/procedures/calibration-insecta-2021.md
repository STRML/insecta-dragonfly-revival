# Insecta Official Actuator Calibration Procedure (Pre-July 2021 Machines)

- **Source document:** `reference/actuator-calibration-2021-07.pdf`
- **Applies to:** Machines running **Insecta's custom ODrive `0.4.8-dev` firmware** (pre-July 2021 shipments).

> **CRITICAL BUG IN JONATHAN ROBSON'S ORIGINAL PDF:**
> Steps **5c** and **6c** in the original PDF contain a copy-paste typo: they repeat `odrv0.axisX.encoder.config.pre_calibrated = 1` instead of **`odrv0.axisX.motor.config.pre_calibrated = 1`**!
> Both the original text and the corrected commands are shown below.

---

## Procedure (Transcribed & Corrected)

### 1. Install `odrivetool`
- Original PDF specified Python 3.8.6 + `pip install odrive`. On macOS for Insecta `0.4.8-dev` (legacy Fibre v0.1), the verified working environment is **Python 3.11 + `odrive==0.4.12`** at `~/.cache/insecta/odrive04-venv` (`DYLD_LIBRARY_PATH=/opt/homebrew/lib ~/.cache/insecta/odrive04-venv/bin/python3.11`; `odrive>=0.6` times out against `0.4.8-dev`).

### 2. Connect & Physically Prepare the Actuator
- Connect USB cable to the ODrive board driving the actuator to be calibrated.
- **Disconnect the actuator from the rig**, lay it **as horizontal as possible**, and **extend it by hand at least 10 cm** so it can move freely in both directions.
- Power on the electronics housing.
- Launch `odrivetool` and wait until `Connected to ODrive ... as odrv0`.

### 3. Calibrate Actuators 1, 3, or 5 (`axis0` / M0 socket)
1. Ensure axis is idle if needed, then run full calibration (`AXIS_STATE_FULL_CALIBRATION_SEQUENCE = 3`):
   ```python
   odrv0.axis0.requested_state = 3
   ```
   *(The actuator will beep, extend, and retract before stopping.)*
2. Mark encoder as pre-calibrated:
   ```python
   odrv0.axis0.encoder.config.pre_calibrated = 1
   ```
3. Mark motor as pre-calibrated (**CORRECTED** — original PDF mistakenly wrote `encoder` again here!):
   ```python
   odrv0.axis0.motor.config.pre_calibrated = 1
   ```
4. Save configuration (must be in IDLE state):
   ```python
   odrv0.save_configuration()
   ```
5. Reboot the ODrive:
   ```python
   odrv0.reboot()
   ```

### 4. Calibrate Actuators 2, 4, or 6 (`axis1` / M1 socket)
Repeat the same steps targeting `axis1`:
```python
odrv0.axis1.requested_state = 3
# Wait for calibration movement to finish, then:
odrv0.axis1.encoder.config.pre_calibrated = 1
odrv0.axis1.motor.config.pre_calibrated = 1   # CORRECTED from original PDF typo
odrv0.save_configuration()
odrv0.reboot()
```

### 5. Reinstall Actuator
- Power off before reconnecting mechanically.
- **Never swap the 3 motor phase wires after calibration!**
