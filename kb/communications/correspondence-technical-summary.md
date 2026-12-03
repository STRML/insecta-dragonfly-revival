# Technical Facts Distilled From Vendor & Community Correspondence

Summary of verifiable hardware, protocol, and firmware facts gathered from 2020-2024 emails with Insecta Tech / Robson CNC and XSimulator.net troubleshooting threads (`Red_shift`, `Will974`, `PeterW`). Personal contact details, private attachments, and private download links have been redacted.

---

## Vendor Correspondence (2020-2023)

- **June 2020 (build progress update):**
  - Confirmed parallel actuator production and planned next-generation electronics (TI motor-control MCU, 50 kHz GaNFET stage with LC sine filter, iC-Haus 22.7-bit optical encoder, 20 mm pitch ballscrew, Android setup tablet).
  - None of that redesign shipped on this unit; the delivered rig uses **3× ODrive v3.6-24V**, **ams `AS5047P` magnetic encoders (4096 CPR ABI)**, and **15 mm pitch ballscrews**.
- **April 2023 (UDP startup / park protocol):**
  - Confirmed the PSU Ethernet bridge accepts plain ASCII over UDP port `20108`:
    - `P3<13>` to lift the platform to center height (startup)
    - `P2<13>` to smoothly lower and park the platform (stop)
    - `A <Axis1..6> <RPM> <ACCEL> <VEL_LIM> <ACCEL_LIM> <GAIN> <RESPONSE> <RPM_GAIN> <TRAVEL><13>` for live motion frames
- **Late 2023 (firmware source lost):**
  - Vendor confirmed the custom ODrive `0.4.8-dev` firmware source code had been lost, then ceased responding around November 2023.

---

## XSimulator Community Findings (2023-2024)

- **`Red_shift` (early Dragonfly CV1.C owner):**
  - Confirmed early Dragonfly units used belt-driven actuators, while later builds transitioned to direct-drive / compact enclosed belt-head ballscrews on ODrive v3.6.
- **`Will974` (`wybosimu.com` / WYBO Controller):**
  - Confirmed Insecta Tech compiled **per-board serial-locked firmware** that cannot be reused across boards - independently corroborated in December 2026 when disassembling `odrive/firmware-axis-56.bin` revealed the 64-bit `serial_number` check at `0x08021808`.
- **`PeterW` (`Wickie`, XSimulator 6-DOF ODrive builder - "Project Phoenix", May 2024):**
  - Derived the actuator **15 mm ballscrew pitch**, **4 pole-pair motors**, and **4096 CPR encoders** from the `axis1-2.json` and `axis3-4.json` ODrive backups.
  - Documented the full stock ODrive `0.5.x` migration and PID tuning workflow for 15 mm-pitch ballscrews (captured in [setup-native-odrive-3.6-peterw.md](../procedures/setup-native-odrive-3.6-peterw.md)).
