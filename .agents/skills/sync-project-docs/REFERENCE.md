# Reference: Insecta Repo File Map, Stale-Assumption Checks & Verification

## 1. Complete Surface Map

| Layer | Files | What must stay in sync |
|---|---|---|
| **Narrative & Agent State** | `README.md`, `TIMELINE.md`, `DEVICE_LOG.md`, `TODO.md`, `CLAUDE.md` | Current rig status (per-axis calibrated/live/fault state), major breakthroughs, wire architecture, exact next steps, durable tooling paths. |
| **Knowledge Base** | `kb/index.md`, `kb/firmware/{protocol-udp-and-uart,insecta-vs-stock-odrive-0.4.8,insecta-odrive-0.4.8-analysis,serial-lock-and-cloning,migration-stock-0.5.x-and-wip-6dof}.md`, `kb/hardware/{board-inventory-and-configs,electronics-and-power,actuators-and-motors,platform-overview,e-stop-design}.md`, `kb/procedures/{calibration-insecta-2021,flypt-mover-profiles,setup-native-odrive-3.6-peterw}.md`, `kb/history/{timeline,company-robson-cnc-insecta,ecosystem-simnerve-thorax-taurus}.md`, `kb/communications/{community-threads-summary,correspondence-technical-summary}.md` | Verified hardware IDs (`ODrive v3.6-24V`, `AS5047P-TS_EK_AB V5.0`, transparent `USR-TCP232-T2`), 5 `0.4.8-dev` firmware bugs, native UDP-to-UART4 protocol, calibration/E-stop details. |
| **Plans** | `plans/README.md`, `plans/00-hardware-audit-and-bench-prep.md`, `plans/01-track-a-revive-insecta-0.4.8.md`, `plans/02-track-b-open-source-odrive-0.5.6.md`, `plans/03-calibration-and-bringup-checklist.md`, `plans/04-tooling-and-automation.md`, `plans/05-sams-rig-checklist.md` | Track A tuning (`100 40 50 50 0 100`), `>= 25 s` post-boot homing, `10 s` `P 3` lift-settle lockout, `USR-TCP232-T2` native `A 1..6` + `G 0 100` framing, measured `20.4-21.4 V` idle bus, completed DFU/bringup state. |
| **Apps, Profiles & Tools** | `gui/{server.py,kinematics.py,index.html,app.js,styles.css}`, `build/profiles/DragonFly-TrackA-Safe.Mover`, `build/configs/track-a-insecta-0.4.8/*.json`, `build/configs/track-b-odrive-0.5.6-24v/*.json`, `build/insecta-0.4.8/*`, `build/odrive-0.5.6-24v/*`, `my_config.json`, `tools/{udp_rig_test.py,audit_board_dumps.py,generate_insecta_configs.py,patch_insecta_fw.py,build_odrive_056_24v.py,probe_odrive.py,probe_eth_bridge.py,track_a_configure.py}` | `gui/app.js` fallback objects & tooltips, `G 0 100` + atomic 6-line `A 1..6` UDP framing, `A -> 20ms -> P0` unlatch, macOS `IP_BOUND_IF` (`25`) + auto-`en6`, both UDP & Serial blocks in `.Mover`, durable venv `~/.cache/insecta/odrive04-venv`. |
| **Tests & Media** | `tests/{hw_guard.py,hw_guard_site/sitecustomize.py,fake_odrive_048.py,test_hw_guard.py,test_fake_odrive_048.py,test_kinematics.py,test_gui_safety.py,test_frontend.py,test_tools.py}`, `photos/*.jpg`, `.agents/skills/sync-project-docs/{SKILL.md,REFERENCE.md}` | Process+child hardware guard, 3-board `0.4.8-dev` firmware simulator, wire parsers, `A -> P0` & native proxy & `IP_BOUND_IF` assertions, per-board `down_at`/`crushed_by` safety invariants, 6-DOF IK/FK kinematics, live frontend tests, CLI/config/firmware-builder tests, zero EXIF/GPS in `photos/*.jpg`. |
| **Read-Only Archives** | `odrive/`, `DragonFly_Info base/`, `reference/` | **NEVER EDIT.** Cite as historical evidence only. |

## 2. Known Stale-Assumption Grep Checklist

Run this grep across live docs, plans, GUI, tools, profiles, and tests (excluding `__pycache__` and read-only archives):

```sh
grep -rnE --exclude-dir=__pycache__ \
  "50 50 50 50 0 50|likely USR-TCP232|mystery.*bridge|may already contain|6\.0 s lockout|6 s homing|6s homing|homing lockout|14-arg.*only|/tmp/odrive04-venv|NUDStartTime>5000|NUDStartTime>9000|G 0 40 40|vel_limit:\s*40|travel:\s*40|firmware-axis-(12|34)-raw|board[0-9]+-base\.json|hardware-audit/|brew install tup|23\.0.{1,5}24\.5 V" \
  README.md TIMELINE.md DEVICE_LOG.md TODO.md CLAUDE.md kb/ plans/ gui/ tools/ tests/ build/profiles/ || true
```

Evaluate every match:
- Historical audit tables/quotes clearly labeled as *original vendor docs* or *pre-fix* (or fallback paths like `_TMP_LEGACY_PY` in `gui/server.py`) are acceptable.
- Active instructions, fallbacks, tooltips, profiles, or live defaults MUST be updated.

## 3. Mandatory Verification Commands

```sh
# 1. Privacy & PII hygiene (zero matches in committed files; brackets avoid self-matching)
grep -rnE --exclude-dir=__pycache__ "[/]Users/|[/]home/|@gmail[.]com|@icloud[.]com" \
  README.md TIMELINE.md DEVICE_LOG.md TODO.md CLAUDE.md .agents/ kb/ plans/ gui/ tools/ tests/ build/profiles/ build/configs/ || true

# 2. Public narrative em-dash hygiene (my-voice uses " - "; hex escape avoids self-matching)
grep -rn $'\xe2\x80\x94' README.md TIMELINE.md DEVICE_LOG.md TODO.md .agents/ || true

# 3. EXIF/XMP/GPS check on public photos (must print zero findings)
python3 -B -c '
import glob
imgs = sorted(glob.glob("photos/*.jpg"))
bad = []
for p in imgs:
    b = open(p, "rb").read()
    for tag in (b"Exif\x00\x00", b"http://ns.adobe.com/xap", b"GPSInfo"):
        if tag in b:
            bad.append((p, tag))
assert not bad, f"Unstripped metadata found: {bad}"
print(f"OK: {len(imgs)} photos stripped clean")
'

# 4. Relative markdown link & HTML src integrity check
python3 -B -c '
import glob, os, re, urllib.parse
files = ["README.md", "TIMELINE.md", "DEVICE_LOG.md", "TODO.md", "CLAUDE.md"]
files += glob.glob("kb/**/*.md", recursive=True) + glob.glob("plans/*.md") + glob.glob(".agents/**/*.md", recursive=True)
broken = []
for f in sorted(set(files)):
    text = open(f, encoding="utf-8").read()
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    for m in re.finditer(r"(?:\[[^\]]*\]\(([^)]+)\)|src=\"([^\"]+)\")", text):
        raw = (m.group(1) or m.group(2)).strip()
        if not raw or raw.startswith(("http://", "https://", "mailto:", "#", "/")):
            continue
        rel = urllib.parse.unquote(raw.split("#", 1)[0])
        if not rel:
            continue
        target = os.path.normpath(os.path.join(os.path.dirname(f), rel))
        if not os.path.exists(target):
            broken.append((f, raw, target))
assert not broken, f"Broken links: {broken}"
print(f"OK: checked {len(set(files))} markdown files, 0 broken links")
'

# 5. Syntax & profile checks (zero bytecode left behind)
python3 -B -c '
import ast, glob
pys = sorted(glob.glob("gui/*.py") + glob.glob("tools/*.py") + glob.glob("tests/*.py"))
for p in pys:
    ast.parse(open(p, encoding="utf-8").read(), filename=p)
print(f"OK: AST parsed {len(pys)} Python files")
'
node --check gui/app.js
grep -q "G 0 100 40 50 50 0 100&lt;13&gt;P3&lt;13&gt;" build/profiles/DragonFly-TrackA-Safe.Mover
grep -q "A 1 &lt;Axis1a&gt;&lt;13&gt;" build/profiles/DragonFly-TrackA-Safe.Mover

# 6. Dry-run CLI wire checks
python3 -B tools/udp_rig_test.py udp p3 --iface en6 --dry-run
python3 -B tools/udp_rig_test.py udp center --iface en6 --dry-run
python3 -B tools/udp_rig_test.py udp nudge --axis 5 --iface en6 --dry-run
python3 -B tools/udp_rig_test.py serial-a --port /dev/null c80 --dry-run

# 7. Full safety, kinematics, frontend, tool & firmware-sim suite (loopback + PTYs + hw_guard)
PYTHONPATH=tests/hw_guard_site INSECTA_NO_HARDWARE=1 python3 -B -m unittest discover -s tests -p "test_*.py" -v
```
