---
name: sync-project-docs
description: Synchronize all Insecta Dragonfly documentation, narrative logs, knowledge base, plans, Mission Control app, profiles, tools, and tests with verified hardware and firmware ground truth. Use after major hardware bringup milestones, firmware/protocol discoveries, GUI or tool changes, or whenever asked to update project docs, narrative, apps, and tests.
---

# Sync Insecta Project Docs, Apps & Tests

Keep every layer of this public restoration repo aligned with verified bench evidence. Never guess hardware facts; cite measured values, addresses, serials, or photos.

## Quick start

1. Inventory what changed since the last sync (`git log -n 10 --stat` + session measurements/photos).
2. Walk the 5 layers below in order using the complete file map in [REFERENCE.md](REFERENCE.md).
3. Run every gate in [REFERENCE.md](REFERENCE.md) (stale-assumption grep, PII/EXIF check, link check, syntax/dry-runs, and full `tests/test_gui_safety.py` and `tests/test_tools.py`) before committing.

## Workflow

### 1. Narrative & session state
Update the human-facing story and live rig status first:
- `README.md` - current status summary, verified hardware/protocol architecture, quick links.
- `TIMELINE.md` - append dated milestones with measured numbers (no vague summaries).
- `DEVICE_LOG.md` - board-by-board NVM state, offsets, R/L, `drive_id`, fault findings.
- `TODO.md` - concise, ordered next-session checklist reflecting exact current physical state.
- `CLAUDE.md` - agent quick-reference: live rig state, firmware bugs, durable tooling paths, safety invariants, and skill pointers.

### 2. Knowledge base (`kb/`)
Update affected leaf nodes across `kb/{firmware,hardware,procedures,history,communications}/` (and `kb/index.md` if adding, renaming, or changing scope):
- `kb/firmware/` - wire protocol (`protocol-udp-and-uart.md`), disassembly diffs (`insecta-vs-stock-odrive-0.4.8.md`), serial lock/cloning, migration paths.
- `kb/hardware/` - board inventory, electronics/power (bridge PCB, rectifiers, splices), actuators/motors/encoders, platform overview, E-stop design.
- `kb/procedures/` - calibration, native ODrive setup, and FlyPT Mover profile guides.
- `kb/history/` & `kb/communications/` - sync `kb/history/timeline.md` with major dated milestones.

### 3. Plans & checklists (`plans/`)
Update `plans/README.md` and `plans/00` through `plans/05` so no step contradicts verified firmware bugs, wiring photos, tool filenames, build artifacts, or current rig state. Clear stale pre-bringup instructions (`hardware-audit/`, `brew install tup`, `st-flash read` on already-flashed boards, wrong idle voltages, or `P3` doing homing).

### 4. Apps, profiles & tools (`gui/`, `build/`, `tools/`)
Audit live defaults, fallback state objects, UI tooltips/placeholders, FlyPT profiles, configs, and CLI tools against verified wire protocol and safety limits:
- `gui/server.py`, `gui/index.html`, `gui/app.js` (wire format, `getUiState()` fallback defaults, tuning floors, lift-settle lockout text, tooltips/placeholders, default NIC + `IP_BOUND_IF`).
- `build/profiles/*.Mover` (both UDP AND Serial output blocks: `NUDStartTime=10000`, `G 0 100 ...`, native `A 1..6` framing) and `build/configs/`.
- `tools/*.py` (CLI defaults, macOS `IP_BOUND_IF` parity in UDP tools, `A -> P0` unlatch, no broken `x` motion, durable `~/.cache/insecta/odrive04-venv` docstrings).

### 5. Tests (`tests/`)
Update `tests/test_gui_safety.py` so wire parsers, mock receivers, unit tests, and the stateful fuzzer explicitly enforce every protocol and safety invariant (`G 0 100`, atomic 6-line `A 1..6` in both `_loop` and FlyPT proxy, `A -> P0` unlatch ordering including `> 120 ms` recovery, macOS `IP_BOUND_IF`, CDC `G 0` checks, accurate comments). Never weaken a safety invariant to make a test pass.

## Mandatory gates before finishing

- **Voice (`my-voice`):** Public narrative (`README.md`, `TIMELINE.md`, `DEVICE_LOG.md`, `TODO.md`, `.agents/`) must read in Sam's voice - verdict first, measured numbers, plain ` - ` hyphens (zero em dashes), zero AI-tell filler or sign-offs.
- **Public privacy / PII / EXIF:** Zero absolute home paths, personal emails/phones, or unstripped EXIF/GPS photos (convert new public photos with `magick <src> -auto-orient -resize 1600x1600\> -strip -quality 84 photos/<dst>.jpg`).
- **Archive immutability:** Never modify read-only archival evidence under `odrive/`, `DragonFly_Info base/`, or `reference/`.
- **Verification:** Run every command in [REFERENCE.md](REFERENCE.md) (stale-pattern grep, PII/EXIF check, em-dash check, markdown link check, full AST + JS syntax checks, profile check, CLI dry-runs, and full `tests/test_gui_safety.py` and `tests/test_tools.py`).
