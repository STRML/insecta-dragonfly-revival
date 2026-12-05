# Dragonfly CV1 / CV1.C Platform Overview & Geometry

- **Model:** Insecta Tech **Dragonfly** (6-DOF Stewart-platform / hexapod motion simulator; commercial series CV1 / CV1.C)
- **Order / Delivery:** Ordered September 2019; arrived ~2021 (last or one of the very last Dragonfly units built before Insecta Tech ceased operations, per `Will974`).
- **Primary Sources:**
  - `DragonFly_Info base/Base.png`
  - `DragonFly_Info base/Platform.png`
  - `DragonFly_Info base/DragonFly.Mover`
  - PeterW FlyPT 3.6.0 Beta native-ODrive profile
  - PeterW Dragonfly layout analysis

---

## Mechanical Layout

### Base (`DragonFly_Info base/Base.png`)
Y-shaped 3-arm sheet-metal / CNC base with central triangular electronics/PSU bay:
- **Top / Rear arm (Power Socket end):** `Axis-1` (left) and `Axis-2` (right)
- **Bottom-Right arm:** `Axis-3` (upper/forward) and `Axis-4` (lower/outer)
- **Bottom-Left arm:** `Axis-6` (upper/forward) and `Axis-5` (lower/outer)
- **Central triangular housing:** Holds the toroidal power transformer, dual rectifier/capacitor PCB banks, three ODrive v3.6-24V boards, brake resistors, and the confirmed transparent **`USR-TCP232-T2`** Ethernet-to-UART4 bridge.

### Upper Platform (`DragonFly_Info base/Platform.png`)
Tapered cockpit deck with front wing-style dash mounts and narrow rear tail mount:
- **Front-Left wing (`Dash` left):** `Axis-1` (front) and `Axis-6` (rear)
- **Front-Right wing (`Dash` right):** `Axis-2` (front) and `Axis-3` (rear)
- **Rear tail:** `Axis-5` (left) and `Axis-4` (right)

> **Important Orientation Note (PeterW Dragonfly layout analysis):**
> Notice that `DragonFly.Mover` (3.5.3) shifted the Mover actuator keys by one index (`key0=Axis2a`, `key1=Axis3a`, `key2=Axis4a`, `key3=Axis5a`, `key4=Axis6a`, `key5=Axis1a`), whereas PeterW FlyPT 3.6.0 Beta native-ODrive profile (3.6.0 Beta) uses `Axis1a`..`Axis6a` sequentially and maps them onto ODrive COM ports as `(Axis6, Axis1)`, `(Axis2, Axis3)`, `(Axis4, Axis5)`. Always verify physical actuator numbering before enabling motion!

---

## Hexapod Geometry Parameters (FlyPT Mover)

Two sets of `LinearHexapod` dimensions exist in the archive:

| Parameter | `DragonFly.Mover` (v3.5.3, Original Insecta/Sam) | PeterW FlyPT 3.6.0 Beta native-ODrive profile (v3.6.0 Beta, PeterW Template — **Needs Verification!**) |
|---|---|---|
| `L1` (Base large side) | `1030 mm` | `1500.0 mm` *(PeterW's own rig placeholder — must be updated to Sam's measured dimensions!)* |
| `L2` (Base small side) | `125 mm` | `105.0 mm` *(placeholder)* |
| `L3` (Platform small side) | `125 mm` | `105.0 mm` *(placeholder)* |
| `L4` (Platform large side) | `1030 mm` | `1500.0 mm` *(placeholder)* |
| `Middle` (Center actuator length) | `1025 mm` | `1150.0 mm` *(placeholder)* |
| `Range` (Half-stroke or full-stroke) | `200 mm` (half-range → 400 mm total) | `430 mm` (cropped `-180..+210` + `190` = `10..400 mm`) |
| `SingularityAngle` | `30.0°` | `10°` |
| `DislocationByTurn` (Ballscrew pitch) | *(handled in ODrive firmware: 15 mm)* | `15 mm` |
| `ActuatorsBitOutput` | `16` bit (`0..65535`) | `18` bit (outputs float Turns via `<TAxisXa>`) |

> **Action Item for Sam:** Before running PeterW FlyPT 3.6.0 Beta native-ODrive profile on the physical rig, measure `L1`, `L2`, `L3`, `L4`, `Middle`, and `Range` directly on the Dragonfly (or start from `DragonFly.Mover`'s `L1=1030, L2=125, L3=125, L4=1030, Middle=1025, Range=200`).
