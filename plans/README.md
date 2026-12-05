# Insecta Dragonfly Revival Plans (`plans/`)

Master roadmap for reviving the **Insecta Tech Dragonfly** 6-DOF simulator from its stalled 2023 state (1 wiped/stock ODrive board, mismatched configs across the other 2 boards, undocumented UDP bridge) to a **fully working, safe, repeatable 6-DOF motion simulator**. *(As of Dec 5, 2026: Phase 0 complete, all 3 boards flashed to Track A unlocked `0.4.8-dev` with unified `drive_id = 120/121/122`, transparent `USR-TCP232-T2` bridge confirmed, and Axes 1–5 lifting/parking cleanly over Ethernet `en6`; Axis 6 parked `IDLE` pending external `~0.016 Ω` Phase B–C short repair.)*

---

## Recommended Strategy: Two-Phase Revival

Do **Phase 0 → Track A first**, then optionally upgrade to **Track B** once the mechanical and electrical baseline is proven:

```
Phase 0: Audit, Backup & Bench Prep (00-hardware-audit-and-bench-prep.md)
   │  • Full 1MB ST-Link dumps of Boards 1-2 & 3-4 (preserve everything!)
   │  • Photograph & identify the green Ethernet/UART bridge PCB
   │  • Read all 3 ODrive serial numbers & measure physical rig dimensions
   ▼
Track A: Revive Original Insecta 0.4.8-dev Stack (01-track-a-revive-insecta-0.4.8.md)
   │  • Strip NVM + apply 1-byte serial-unlock patch to firmware-axis-56.bin
   │  • Flash via USB DFU / ST-Link; unify configs (drive_id 120/121/122, trav_upper_lim=140000, Ipeak=70A)
   │  • Calibrate disconnected actuators; verify P3/P2 + native A 1..6 over USR-TCP232-T2 (DragonFly-TrackA-Safe.Mover)
   │  → RESULT: All 6 axes working with zero rewiring & proven hardware health!
   ▼  (Optional / Long-Term)
Track B: Open-Source ODrive 0.5.6 (v3.6-24V) Liberation (02-track-b-open-source-odrive-0.5.6.md)
      • Recompile chiarelloa's 0.5.6 fork for CONFIG_BOARD_VERSION=v3.6-24V
      • Soft travel limits (trav_upper_lim=34.0 turns) + optional stall-homing port
      • Direct USB (isolated) or USR-TCP232-T2 Ethernet-to-Serial + FlyPT Mover 3.7+
      → RESULT: 100% open-source, maintainable, modern 2 ms-capable rig!
```

---

## Track Comparison Matrix

| Criterion | **Track A: Patched Insecta `0.4.8-dev`** | **Track B: Recompiled Open-Source `0.5.6` (`v3.6-24V`)** |
|---|---|---|
| **Time to first full 6-axis lift** | **Fastest** (1–2 bench sessions) | Medium–Long (requires firmware build, rewiring comms, full PID tuning) |
| **Rewiring required** | **None** — keeps built-in PSU UDP bridge | Moderate — bypasses Insecta bridge (3× isolated USB or 3× `USR-TCP232-T2` Ethernet) |
| **Bottom deadstop homing** | **Built-in** (automatic boot stall homing at `t = 24 s`, `-2000 counts/s`, `30 A` — no endstops needed) | Manual full-retract at boot by default (or add optical endstops / port stall homing into `0.5.6` C++) |
| **Firmware soft travel limits** | **Built-in** (`trav_upper_lim = 140,000` counts) | **Built-in** (`trav_upper_lim = 34.0` turns via `chiarelloa` patch) |
| **PID tuning risk (15 mm pitch)** | **Already tuned by Insecta** | Must tune `pos_gain`/`vel_gain`/`vel_integrator_gain` from scratch under high-current 15 mm pitch |
| **Long-term maintainability** | Closed binary blob (`0.4.8-dev`); limit Mover to `>= 5 ms` | **100% open-source C++**; modern FlyPT Mover `3.7+` @ `2 ms` |
| **Hardware damage risk** | Low if NVM is stripped & phase wires aren't swapped | Moderate during initial PID tuning (keep hand on E-stop!) |

---

## Plan Index

1. **[00-hardware-audit-and-bench-prep.md](./00-hardware-audit-and-bench-prep.md)** — Non-destructive inspection, full backups of all 3 boards, bridge PCB identification, motor-wire labeling, and physical rig measurements.
2. **[01-track-a-revive-insecta-0.4.8.md](./01-track-a-revive-insecta-0.4.8.md)** — Exact procedure to generate an unlocked, NVM-stripped `0.4.8-dev` flash image, flash via USB DFU / ST-Link, fix the `drive_id`/`trav_upper_lim`/`vel_limit` bugs across all 3 boards, and verify UDP `P3`/`P2` + native `A 1..6` motion over `USR-TCP232-T2`.
3. **[02-track-b-open-source-odrive-0.5.6.md](./02-track-b-open-source-odrive-0.5.6.md)** — Exact build & migration plan for open-source ODrive `0.5.6` compiled for **`v3.6-24V`**, comms upgrade (`USR-TCP232-T2` vs isolated USB), PeterW config adaptation, and 15 mm-pitch PID tuning.
4. **[03-calibration-and-bringup-checklist.md](./03-calibration-and-bringup-checklist.md)** — Gate-by-gate physical safety & commissioning checklist (1-axis bench → 2-axis board → unloaded 6-axis frame → loaded seated test).
5. **[04-tooling-and-automation.md](./04-tooling-and-automation.md)** — Local scripts implemented in `tools/` (`patch_insecta_fw.py`, `audit_board_dumps.py`, `generate_insecta_configs.py`, `udp_rig_test.py`, `build_odrive_056_24v.py`).
6. **[05-sams-rig-checklist.md](./05-sams-rig-checklist.md)** — Printable/phone-friendly rig-side photo shot list, physical tape measurements, `odrivetool` readbacks, and `st-flash` backup commands.

---

## Non-Negotiable Safety Gates (Apply to ALL Plans)

- **24V Hardware Only:** Every ODrive board is **`ODrive v3.6-24V`**. Never flash a `v3.6-56V` image (such as the precompiled `.hex`/`.dfu` in `odrive/wip-6dof-odrive-firmware.zip`).
- **Two-Person Mechanical Safety:** As Sam noted, disconnecting actuators from the upper platform is a two-person job because the 15 mm ballscrews back-drive and the platform will drop. Block/crib the upper platform solidly on sawhorses or wooden cribbing before detaching any actuator!
- **Never Swap Motor Phase Wires Post-Calibration:** Label all 3 phase wires (`U/V/W` or `1/2/3`) and terminal blocks before disconnecting anything.
- **Keep a Hardware E-Stop / Main Power Cutoff Within Reach:** Never test new firmware or PID gains without immediate one-hand AC/DC power cutoff.
