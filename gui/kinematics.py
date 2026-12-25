"""
6-DOF Stewart platform kinematics for the Insecta Dragonfly (Base.png + Platform.png).

+X = Right, +Y = Forward (Dash / Power Socket), +Z = Up. Lengths are in mm, angles in degrees.
Unified Track A trav_upper_lim = 140,000 counts -> 512.70 mm full stroke.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

Vec3 = tuple[float, float, float]
Mat3 = tuple[Vec3, Vec3, Vec3]


def finite_float(val: Any, lo: float, hi: float, name: str = "value") -> float:
    if isinstance(val, bool):
        raise ValueError(f"Invalid boolean for {name}")
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"Non-finite value for {name}: {val}")
    return max(lo, min(hi, f))


def _ring_geometry(long_span: float, short_span: float) -> tuple[float, float]:
    ratio = short_span / max(long_span, 1.0)
    s60 = math.sin(math.radians(60.0))
    c60 = math.cos(math.radians(60.0))
    alpha = math.atan2(ratio * s60, 1.0 + ratio * c60)
    radius = short_span / (2.0 * math.sin(alpha))
    return radius, alpha


def _pt_deg(radius: float, deg: float) -> Vec3:
    rad = math.radians(deg)
    return (radius * math.cos(rad), radius * math.sin(rad), 0.0)


def _build_dragonfly_anchors() -> tuple[list[Vec3], list[Vec3]]:
    rb, a_rad = _ring_geometry(1030.0, 125.0)
    rp, b_rad = _ring_geometry(1030.0, 125.0)
    a = math.degrees(a_rad)
    b = math.degrees(b_rad)

    base = [
        _pt_deg(rb, 90.0 + a),    # Axis 1: Front-Left (Power Socket arm)
        _pt_deg(rb, 90.0 - a),    # Axis 2: Front-Right (Power Socket arm)
        _pt_deg(rb, -30.0 + a),   # Axis 3: Rear-Right arm (front side)
        _pt_deg(rb, -30.0 - a),   # Axis 4: Rear-Right arm (rear side)
        _pt_deg(rb, -150.0 + a),  # Axis 5: Rear-Left arm (rear side)
        _pt_deg(rb, -150.0 - a),  # Axis 6: Rear-Left arm (front side)
    ]
    plat = [
        _pt_deg(rp, 150.0 - b),   # Axis 1: Front-Left wing (front side)
        _pt_deg(rp, 30.0 + b),    # Axis 2: Front-Right wing (front side)
        _pt_deg(rp, 30.0 - b),    # Axis 3: Front-Right wing (rear side)
        _pt_deg(rp, -90.0 + b),   # Axis 4: Rear tail (right side)
        _pt_deg(rp, -90.0 - b),   # Axis 5: Rear tail (left side)
        _pt_deg(rp, 150.0 + b),   # Axis 6: Front-Left wing (rear side)
    ]
    return base, plat


BASE_PTS, PLAT_PTS = _build_dragonfly_anchors()
BASE_WORLD = [[round(c, 2) for c in pt] for pt in BASE_PTS]
NOMINAL_LENGTH = 1025.0
FULL_STROKE_MM = (140000.0 / 4096.0) * 15.0  # 512.695 mm
HALF_STROKE_MM = FULL_STROKE_MM * 0.5        # 256.348 mm
MIN_LENGTH_MM = NOMINAL_LENGTH - HALF_STROKE_MM
MIN_ELEVATION_DEG = 30.0
_SIN_MIN_ELEVATION = math.sin(math.radians(MIN_ELEVATION_DEG))

_LEG_SPAN_SQ = (PLAT_PTS[0][0] - BASE_PTS[0][0]) ** 2 + (PLAT_PTS[0][1] - BASE_PTS[0][1]) ** 2
_PLATFORM_RADIUS = math.hypot(PLAT_PTS[0][0], PLAT_PTS[0][1])


def _level_height(leg_length: float) -> float:
    """Platform height above the base when all six legs share one length."""
    return math.sqrt(max(100.0, leg_length * leg_length - _LEG_SPAN_SQ))


NOMINAL_Z = _level_height(NOMINAL_LENGTH)

POSE_LIMITS = {
    "surge": (-100.0, 100.0),
    "sway": (-100.0, 100.0),
    "heave": (-120.0, 120.0),
    "roll": (-14.0, 14.0),
    "pitch": (-14.0, 14.0),
    "yaw": (-16.0, 16.0),
}


def _rotation(roll_deg: float, pitch_deg: float, yaw_deg: float) -> Mat3:
    """Rz(yaw) * Ry(roll) * Rx(pitch): pitch tips about +X (right), roll about +Y (forward)."""
    rx, ry, rz = math.radians(pitch_deg), math.radians(roll_deg), math.radians(yaw_deg)
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    return (
        (cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx),
        (sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx),
        (-sy, cy * sx, cy * cx),
    )


def _rpy_deg(rot: Mat3) -> tuple[float, float, float]:
    roll = math.asin(max(-1.0, min(1.0, -rot[2][0])))
    pitch = math.atan2(rot[2][1], rot[2][2])
    yaw = math.atan2(rot[1][0], rot[0][0])
    return math.degrees(roll), math.degrees(pitch), math.degrees(yaw)


def _apply(rot: Mat3, p: Vec3) -> Vec3:
    return (
        rot[0][0] * p[0] + rot[0][1] * p[1] + rot[0][2] * p[2],
        rot[1][0] * p[0] + rot[1][1] * p[1] + rot[1][2] * p[2],
        rot[2][0] * p[0] + rot[2][1] * p[1] + rot[2][2] * p[2],
    )


def _eval_ik_raw(tx: float, ty: float, tz: float, roll_deg: float, pitch_deg: float,
                 yaw_deg: float) -> tuple[list[float], list[float], list[list[float]], bool]:
    rot = _rotation(roll_deg, pitch_deg, yaw_deg)
    lengths_mm: list[float] = []
    norms: list[float] = []
    plat_world: list[list[float]] = []
    valid = True

    for base_pt, plat_pt in zip(BASE_PTS, PLAT_PTS):
        px, py, pz = _apply(rot, plat_pt)
        wx, wy, wz = px + tx, py + ty, pz + NOMINAL_Z + tz
        plat_world.append([round(wx, 2), round(wy, 2), round(wz, 2)])

        dx, dy, dz = wx - base_pt[0], wy - base_pt[1], wz - base_pt[2]
        length = math.sqrt(dx * dx + dy * dy + dz * dz)
        norm = (length - MIN_LENGTH_MM) / FULL_STROKE_MM
        if norm < 0.05 or norm > 0.95 or length < 1.0 or (dz / length) < _SIN_MIN_ELEVATION:
            valid = False
        lengths_mm.append(round(length, 2))
        norms.append(norm)

    return lengths_mm, norms, plat_world, valid


def compute_ik(pose: Mapping[str, float]) -> dict[str, Any]:
    tx, ty, tz, roll, pitch, yaw = (
        finite_float(pose.get(k, 0.0), *POSE_LIMITS[k], k) for k in ("sway", "surge", "heave", "roll", "pitch", "yaw")
    )
    lengths_mm, norms, plat_world, valid = _eval_ik_raw(tx, ty, tz, roll, pitch, yaw)
    clamped = not valid
    if clamped:
        lo, hi = 0.0, 1.0
        best = _eval_ik_raw(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        for _ in range(14):
            mid = 0.5 * (lo + hi)
            cand = _eval_ik_raw(tx * mid, ty * mid, tz * mid, roll * mid, pitch * mid, yaw * mid)
            if cand[3]:
                best = cand
                lo = mid
            else:
                hi = mid
        lengths_mm, norms, plat_world, _ = best

    return {
        "lengths_mm": lengths_mm,
        "u16": [int(round(max(0.0, min(1.0, n)) * 65535.0)) for n in norms],
        "plat_world": plat_world,
        "base_world": [list(pt) for pt in BASE_WORLD],
        "clamped": clamped,
    }


def axes_to_lengths(axes_u16: Sequence[float], travel_pct: float = 100.0) -> list[float]:
    """Physical leg lengths for A-frame targets. The firmware scales every target by G's travel percentage."""
    stroke = FULL_STROKE_MM * travel_pct / 100.0
    return [MIN_LENGTH_MM + (v / 65535.0) * stroke for v in axes_u16]


FK_MAX_ITERS = 15
FK_CONVERGED_MM = 1e-4
FK_FEASIBLE_MM = 0.5
_FK_MAX_STEP_MM = 250.0  # Per iteration, with rotations measured as arc length at the platform ring


def _leg_residuals(trans: Vec3, rot: Mat3, lengths: Sequence[float]) -> tuple[list[float], list[list[float]]]:
    """Length errors and their Jacobian over (translation, rotation * platform radius), all in mm."""
    residuals: list[float] = []
    jacobian: list[list[float]] = []
    for base_pt, plat_pt, target in zip(BASE_PTS, PLAT_PTS, lengths):
        arm = _apply(rot, plat_pt)
        leg = tuple(arm[k] + trans[k] - base_pt[k] for k in range(3))
        length = max(1e-6, math.sqrt(leg[0] ** 2 + leg[1] ** 2 + leg[2] ** 2))
        ux, uy, uz = leg[0] / length, leg[1] / length, leg[2] / length
        residuals.append(length - target)
        jacobian.append([
            ux, uy, uz,
            (arm[1] * uz - arm[2] * uy) / _PLATFORM_RADIUS,
            (arm[2] * ux - arm[0] * uz) / _PLATFORM_RADIUS,
            (arm[0] * uy - arm[1] * ux) / _PLATFORM_RADIUS,
        ])
    return residuals, jacobian


def _damped_step(residuals: list[float], jacobian: list[list[float]], damping: float) -> list[float]:
    """Solve (JtJ + damping * I) step = -Jt r. The damping keeps the matrix positive definite, so no pivoting."""
    a = [[sum(row[i] * row[j] for row in jacobian) + (damping if i == j else 0.0) for j in range(6)]
         + [-sum(row[i] * r for row, r in zip(jacobian, residuals))] for i in range(6)]
    for col in range(6):
        for row in range(col + 1, 6):
            factor = a[row][col] / a[col][col]
            for k in range(col, 7):
                a[row][k] -= factor * a[col][k]
    step = [0.0] * 6
    for row in range(5, -1, -1):
        step[row] = (a[row][6] - sum(a[row][k] * step[k] for k in range(row + 1, 6))) / a[row][row]
    size = math.sqrt(sum(s * s for s in step))
    scale = min(1.0, _FK_MAX_STEP_MM / size) if size > 0.0 else 1.0
    return [s * scale for s in step]


def _rotate_by(rot: Mat3, wx: float, wy: float, wz: float) -> Mat3:
    """Apply a world-frame rotation vector (radians) in front of rot."""
    angle = math.sqrt(wx * wx + wy * wy + wz * wz)
    if angle < 1e-15:
        return rot
    x, y, z = wx / angle, wy / angle, wz / angle
    c, s = math.cos(angle), math.sin(angle)
    v = 1.0 - c
    turn: Mat3 = (
        (c + x * x * v, x * y * v - z * s, x * z * v + y * s),
        (y * x * v + z * s, c + y * y * v, y * z * v - x * s),
        (z * x * v - y * s, z * y * v + x * s, c + z * z * v),
    )
    cols = [_apply(turn, (rot[0][j], rot[1][j], rot[2][j])) for j in range(3)]
    return (
        (cols[0][0], cols[1][0], cols[2][0]),
        (cols[0][1], cols[1][1], cols[2][1]),
        (cols[0][2], cols[1][2], cols[2][2]),
    )


def _cost(residuals: Sequence[float]) -> float:
    return sum(r * r for r in residuals)


def _fk_start(lengths: Sequence[float], initial_pose: Mapping[str, float] | None) -> tuple[Vec3, Mat3]:
    """Level platform at the mean leg length, or initial_pose when that one already fits the lengths better."""
    level: tuple[Vec3, Mat3] = ((0.0, 0.0, _level_height(sum(lengths) / 6.0)), _rotation(0.0, 0.0, 0.0))
    if initial_pose is None:
        return level
    sway, surge, heave, roll, pitch, yaw = (
        float(initial_pose.get(k, 0.0)) for k in ("sway", "surge", "heave", "roll", "pitch", "yaw")
    )
    if not all(math.isfinite(v) for v in (sway, surge, heave, roll, pitch, yaw)) or NOMINAL_Z + heave <= 0.0:
        return level
    warm: tuple[Vec3, Mat3] = ((sway, surge, NOMINAL_Z + heave), _rotation(roll, pitch, yaw))
    return min((level, warm), key=lambda start: _cost(_leg_residuals(*start, lengths)[0]))


def compute_fk(lengths_mm: Sequence[float], initial_pose: Mapping[str, float] | None = None) -> dict[str, Any]:
    """
    Find the platform pose that best fits six leg lengths, in at most FK_MAX_ITERS damped steps.

    Lengths no rigid platform can reach still give the closest finite pose, with the worst leg error in residual_mm.
    feasible needs a fit within FK_FEASIBLE_MM and every leg above MIN_ELEVATION_DEG, the limit compute_ik also uses,
    so one actuator run out alone on the bench reads as infeasible above about 94 percent of its stroke. Pass pose back as
    initial_pose to warm start.
    """
    if len(lengths_mm) != 6:
        raise ValueError(f"Expected 6 leg lengths, got {len(lengths_mm)}")
    lengths = [finite_float(v, 0.0, 10.0 * NOMINAL_LENGTH, f"length[{i}]") for i, v in enumerate(lengths_mm)]
    trans, rot = _fk_start(lengths, initial_pose)
    residuals, jacobian = _leg_residuals(trans, rot, lengths)
    damping = 1e-4
    iterations = 0
    while iterations < FK_MAX_ITERS and max(map(abs, residuals)) > FK_CONVERGED_MM:
        iterations += 1
        step = _damped_step(residuals, jacobian, damping)
        cand_trans = (trans[0] + step[0], trans[1] + step[1], trans[2] + step[2])
        cand_rot = _rotate_by(rot, *(s / _PLATFORM_RADIUS for s in step[3:]))
        cand_residuals, cand_jacobian = _leg_residuals(cand_trans, cand_rot, lengths)
        if cand_trans[2] > 0.0 and _cost(cand_residuals) < _cost(residuals):
            trans, rot, residuals, jacobian = cand_trans, cand_rot, cand_residuals, cand_jacobian
            damping = max(1e-9, damping * 0.1)
        else:
            damping *= 10.0

    roll, pitch, yaw = _rpy_deg(rot)
    residual = max(map(abs, residuals))
    plat_world = [[c + t for c, t in zip(_apply(rot, p), trans)] for p in PLAT_PTS]
    legs_upright = all(
        w[2] >= _SIN_MIN_ELEVATION * math.dist(w, b) for w, b in zip(plat_world, BASE_PTS)
    )
    return {
        "plat_world": [[round(c, 2) for c in w] for w in plat_world],
        "rpy": [round(roll, 3), round(pitch, 3), round(yaw, 3)],
        "feasible": residual <= FK_FEASIBLE_MM and legs_upright,
        "residual_mm": round(residual, 3),
        "iterations": iterations,
        "pose": {"surge": trans[1], "sway": trans[0], "heave": trans[2] - NOMINAL_Z,
                 "roll": roll, "pitch": pitch, "yaw": yaw},
    }
