"""High-fidelity 3-board Insecta ODrive 0.4.8-dev firmware simulator.

Models the verified ARM Thumb-2 behavior of ``odrive/firmware-axis-56.bin``:
  - Wire framing: ``\\r``, ``\\n``, and ``!`` terminators (0x080219e6), ``;`` comments
    (0x080217ce), and ``*<decimal_xor>`` checksums (0x080217c4 / 0x0802182c).
  - Zero-tick same-packet execution (no 8 kHz cycle between lines in one datagram).
  - Lazy closed-form stepping across boot ``dead_timer`` homing, ``P 1`` 8 kHz decay
    (stops as soon as ``vel_limit < 2000.0`` -> 461 ticks -> ~1991.39 counts/s),
    ``P 2`` park taper, ``P 3`` lift/sign-bug runaway, and 150 ms ``charge_pump`` latch.
  - All 5 verified firmware bugs plus ``sscanf("A %u %f")``, broken ``x``,
    ``c8`` / ``C 7`` / ``C 8``, ``T 48`` / ``E2`` / ``T 100``, and OOB axis traps.
"""

from __future__ import annotations

import errno
import fcntl
import math
import os
import re
import select
import socket
import struct
import termios
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

CONTROL_HZ = 8000.0
CHARGE_PUMP_TICKS = 1200.0
UNDERVOLT_TICKS = 80
P1_DECAY_FLOOR = 2000.0
TRAV_LOWER_BOUNCE = -500.0
TRAV_UPPER_BOUNCE = 200.0
BOUNCE_VEL = 7000.0
PARK_TAPER_SLOPE = 2.0
PARK_STOP_MARGIN = 100.0
PARK_INTEGRATOR_DECAY = 0.9995
LIFT_DONE_TOL = 100.0
MAX_LINE_BYTES = 256
AXIS_ERROR_UNDER_VOLTAGE = 0x0002
AXIS_ERROR_OVER_VOLTAGE = 0x0004

DRIVE_ID_ENCODE: dict[int, int] = {
    120: 0,
    121: 1,
    122: 2,
    1: 3,
    2: 4,
    3: 5,
    4: 6,
    5: 7,
    6: 8,
}
DRIVE_ID_DECODE: dict[int, int] = {v: k for k, v in DRIVE_ID_ENCODE.items()}
BOARD_SPECS: tuple[tuple[int, int], ...] = (
    (120, 35533162360918),
    (121, 35717845954646),
    (122, 35700666019926),
)
BUMP_INDEX_BY_GLOBAL_AXIS: dict[int, int] = {1: 0, 2: 1, 3: 1, 4: 3, 5: 2, 6: 0}

_P_RE = re.compile(r"^P\s*(\d+)")
_C_LOWER_RE = re.compile(r"^c\s*(\d+)")
_E_RE = re.compile(r"^E\s*(\d+)\s+(\S+)")
_A_RE = re.compile(r"^A\s+(\d+)\s+(\S+)")
_T_RE = re.compile(r"^T\s+(\d+)(?:\s+(.*))?$")
_G_RE = re.compile(r"^G(?:\s+(.*))?$")
_X_RE = re.compile(r"^x\s+(\d+)(?:\s+(.*))?$")
_C_UPPER_RE = re.compile(r"^C\s+(\d+)(?:\s+(.*))?$")


def _f32(val: float) -> float:
    return struct.unpack("<f", struct.pack("<f", float(val)))[0]


P1_DECAY_FACTOR = _f32(0.99)
_INV_22 = _f32(1.0 / 22.0)
_RESP_SCALE = _f32(40.0 / 143.0)
_RPM_GAIN_SCALE = _f32(0.05)


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _parse_c_float(tok: str) -> float | None:
    try:
        return float(tok)
    except ValueError:
        return None


def _parse_checksum_uint(text: str) -> int | None:
    m = re.match(r"^\s*(\d+)", text)
    if m is None:
        return None
    return int(m.group(1))


def tokenize_wire_stream(buf: bytearray) -> list[bytes]:
    """Split raw UART/UDP bytes on CR, LF, or '!' matching 0x080219e6."""
    lines: list[bytes] = []
    cur = bytearray()
    for b in buf:
        if b in (0x0D, 0x0A, 0x21):
            if cur:
                lines.append(bytes(cur))
                cur.clear()
        else:
            if len(cur) >= MAX_LINE_BYTES:
                cur.clear()
            cur.append(b)
    buf[:] = cur
    return lines


def strip_comment_and_verify_checksum(raw_line: bytes) -> str | None:
    """Apply 0x080217c4..0x08021840 ';' comment truncation and '*<uint>' XOR check."""
    semi = raw_line.find(b";")
    body = raw_line if semi < 0 else raw_line[:semi]
    if len(body) > MAX_LINE_BYTES:
        body = body[:MAX_LINE_BYTES]
    star = body.find(b"*")
    if star >= 0:
        payload = body[:star]
        xor = 0
        for byte in payload:
            xor ^= byte
        expected_raw = body[star + 1 :].decode("ascii", "ignore")
        expected = _parse_checksum_uint(expected_raw)
        if expected is None or expected != xor:
            return None
        body = payload
    return body.decode("ascii", "ignore").strip()


@dataclass(frozen=True)
class Violation:
    """Recorded hardware-safety or firmware-trap violation."""

    kind: str
    drive_id: int
    axis: int | None
    time_s: float
    detail: str


class FakeClock:
    """Thread-safe virtual monotonic clock that notifies registered hooks on advance."""

    def __init__(self, start: float = 100.0) -> None:
        self._lock = threading.RLock()
        self._t = float(start)
        self._hooks: list[Callable[[float], None]] = []

    def now(self) -> float:
        with self._lock:
            return self._t

    def __call__(self) -> float:
        return self.now()

    def add_hook(self, hook: Callable[[float], None]) -> None:
        with self._lock:
            if hook not in self._hooks:
                self._hooks.append(hook)

    def remove_hook(self, hook: Callable[[float], None]) -> None:
        with self._lock:
            if hook in self._hooks:
                self._hooks.remove(hook)

    def advance(self, dt: float) -> float:
        step = float(dt)
        if not math.isfinite(step) or step < 0.0:
            raise ValueError(f"FakeClock.advance requires finite dt >= 0, got {dt!r}")
        with self._lock:
            self._t += step
            now = self._t
            hooks = list(self._hooks)
        for hook in hooks:
            hook(now)
        return now

    def sleep(self, dt: float) -> None:
        step = float(dt)
        if not math.isfinite(step) or step < 0.0:
            raise ValueError(f"FakeClock.sleep requires finite dt >= 0, got {dt!r}")
        if step > 0.0:
            self.advance(step)


@dataclass
class AxisState:
    drive_id: int
    pole_pairs: int = 4
    cpr: int = 4096
    use_index: int = 1
    encoder_pre_calibrated: int = 1
    motor_pre_calibrated: int = 1
    trav_lower_lim: float = 0.0
    trav_upper_lim: float = 140000.0
    duty_cycle_time: float = 1.5
    current_cont: float = 40.0
    current_peak: float = 70.0
    current_lim_tolerance: float = 1.25
    input_bitrate: float = 16.0
    dead_current: float = 30.0
    dead_speed: float = -2000.0
    dead_timer: float = 24000.0
    dead_lift: float = 150.0
    pitch: float = 15.0
    stroke: float = 600.0
    turns: float = 3000.0
    pos_gain: float = 1.0
    vel_limit: float = 204800.0
    vel_ramp_rate: float = 200000.0
    vel_ramp_enable: bool = True
    dc_bus_overvoltage_trip_level: float = 25.92
    dc_bus_undervoltage_trip_level: float = 8.0
    charge_pump_enable: bool = True
    duty_cycle_limiter: bool = True
    rpm_gain: float = 0.2

    pos: float = 0.0
    vel: float = 0.0
    vel_setpoint: float = 0.0
    pos_setpoint: float = 0.0
    a_target_pos: float | None = None
    current_ff: float = 0.0
    iq_measured: float = 0.0
    vel_integrator_current: float = 0.0
    control_mode: int = 2
    current_state: int = 8
    error: int = 0
    accel: float = 200000.0
    vgain: float = 2.0
    resp_gain: float = 10.0
    travel: float = 1.0
    sim_rpm: float = 0.0
    throttle: float = 0.0
    bumps: list[float] = field(default_factory=lambda: [0.0, 0.0, 0.0, 0.0])
    charge_pump: float = 0.0
    hold_zero: bool = False
    parking: bool = False
    pausing: bool = False
    pause_ticks: float = 1.0
    lift_state: float = 0.0
    lift_hijacked: bool = False
    deadstop_calibrate: bool = False
    deadstop_found: bool = True
    rpm_enable: bool = False
    undervolt_cnt: int = 0
    overvolt_cnt: int = 0
    inv_temp_c: float = 32.0
    ibus_total_a: float = 0.0
    brake_clamp_active: bool = False
    brake_duty: float = 0.0
    _tick_rem: float = 0.0


class FakeODrive048Board:
    """Single dual-axis Insecta ODrive 0.4.8-dev firmware state machine."""

    def __init__(
        self,
        drive_id: int,
        serial_dec: int,
        clock: FakeClock,
        *,
        booted: bool = True,
        serial_lock_target: int | None = None,
        vbus_voltage: float = 21.447,
        vbus_initial: float = 21.447,
    ) -> None:
        self.drive_id = int(drive_id)
        self.serial_dec = int(serial_dec)
        self.clock = clock
        self.serial_lock_target = serial_lock_target
        self.vbus_voltage = float(vbus_voltage)
        self.vbus_initial = float(vbus_initial)

        self._lock = threading.RLock()
        self._rx_buf = bytearray()
        self._violations: list[Violation] = []
        self._last_t = clock.now()
        self._boot_t = self._last_t - (25.0 if booted else 0.0)

        self.axes = [
            AxisState(drive_id=self.drive_id, deadstop_found=booted),
            AxisState(drive_id=self.drive_id, deadstop_found=booted),
        ]
        self.clock.add_hook(self.step_to)

    def close(self) -> None:
        self.clock.remove_hook(self.step_to)

    def reboot(self, *, uptime_ms: float = 0.0) -> None:
        with self._lock:
            now = self.clock.now()
            self._last_t = now
            self._boot_t = now - uptime_ms / 1000.0
            self._rx_buf.clear()
            booted = uptime_ms >= 24000.0
            for ax in self.axes:
                ax.vel = 0.0
                ax.vel_setpoint = 0.0
                ax.a_target_pos = None
                ax.control_mode = 2
                ax.charge_pump = 0.0
                ax.hold_zero = False
                ax.parking = False
                ax.pausing = False
                ax.lift_state = 0.0
                ax.lift_hijacked = False
                ax.deadstop_calibrate = False
                ax.deadstop_found = booted
                ax.undervolt_cnt = 0
                ax.overvolt_cnt = 0
                ax.error = 0

    def uptime_ms(self, now: float | None = None) -> float:
        with self._lock:
            t = self._last_t if now is None else now
            return max(0.0, (t - self._boot_t) * 1000.0)

    def set_vbus(self, vbus_voltage: float, *, vbus_initial: float | None = None) -> None:
        with self._lock:
            self.vbus_voltage = float(vbus_voltage)
            if vbus_initial is not None:
                self.vbus_initial = float(vbus_initial)
            self._update_brake_clamp()

    def violations(self) -> list[Violation]:
        with self._lock:
            return list(self._violations)

    def clear_violations(self) -> None:
        with self._lock:
            self._violations.clear()

    def _record_violation(self, kind: str, axis: int | None, detail: str) -> None:
        self._violations.append(
            Violation(
                kind=kind,
                drive_id=self.drive_id,
                axis=axis,
                time_s=self._last_t,
                detail=detail,
            )
        )

    def _update_brake_clamp(self) -> None:
        for ax in self.axes:
            v_ov = ax.dc_bus_overvoltage_trip_level
            margin = (2.0 / 3.0) * (v_ov - self.vbus_initial)
            if margin >= 2.0 and self.vbus_voltage > (v_ov - margin):
                ax.brake_clamp_active = True
                ax.brake_duty = 0.80
            else:
                ax.brake_clamp_active = False
                ax.brake_duty = 0.0
                if self.vbus_voltage > v_ov and margin < 2.0:
                    self._record_violation(
                        "dead_brake_violation",
                        0 if ax is self.axes[0] else 1,
                        f"vbus={self.vbus_voltage:.2f}V > v_ov={v_ov:.2f}V with margin={margin:.2f}V < 2.0V",
                    )

    def _axis_for_global_id(self, global_id: int) -> int | None:
        did = self.axes[0].drive_id
        if did == 120:
            return 0 if global_id == 1 else (1 if global_id == 2 else None)
        if did == 121:
            return 0 if global_id == 3 else (1 if global_id == 4 else None)
        if did == 122:
            return 0 if global_id == 5 else (1 if global_id == 6 else None)
        if 1 <= did <= 6 and global_id == did:
            return 0
        return None

    def _advance_p1_decay(self, ax: AxisState, ticks: int) -> int:
        """Advance exact float32 P 1 decay; returns ticks consumed."""
        if ticks <= 0 or not ax.pausing:
            return 0
        if not math.isfinite(ax.vel_limit):
            return ticks
        if ax.vel_limit < P1_DECAY_FLOOR:
            ax.pause_ticks = 0.25
            ax.pausing = False
            ax.hold_zero = True
            ax.vel_setpoint = 0.0
            ax.vel = 0.0
            return 1
        est = math.ceil(math.log(P1_DECAY_FLOOR / ax.vel_limit) / math.log(P1_DECAY_FACTOR))
        if est > 5000 and ticks < est - 4:
            v = _f32(ax.vel_limit)
            scale = _f32(P1_DECAY_FACTOR ** ticks)
            cand = _f32(v * scale)
            if cand >= P1_DECAY_FLOOR:
                ax.vel_limit = cand
                ax.charge_pump = 0.0
                ax.hold_zero = False
                return ticks
        v = _f32(ax.vel_limit)
        used = 0
        while used < ticks and ax.pausing:
            ax.hold_zero = False
            v = _f32(v * P1_DECAY_FACTOR)
            ax.vel_limit = v
            ax.charge_pump = 0.0
            used += 1
            if v < P1_DECAY_FLOOR:
                ax.pause_ticks = 0.25
                ax.pausing = False
                ax.hold_zero = True
                ax.vel_setpoint = 0.0
                ax.vel = 0.0
                break
        return used

    def _step_axis_segment(self, ax_idx: int, ax: AxisState, dt: float, t0: float) -> None:
        if dt <= 0.0 or ax.current_state != 8:
            return
        ticks_f = ax._tick_rem + dt * CONTROL_HZ
        whole_ticks = int(math.floor(ticks_f + 1e-12))
        ax._tick_rem = max(0.0, ticks_f - whole_ticks)

        # Bug 3: OV check increments undervolt_cnt instead of overvolt_cnt.
        if self.vbus_voltage > ax.dc_bus_overvoltage_trip_level:
            ax.undervolt_cnt += whole_ticks
        elif self.vbus_voltage < ax.dc_bus_undervoltage_trip_level:
            ax.undervolt_cnt += whole_ticks
            if ax.undervolt_cnt >= UNDERVOLT_TICKS:
                ax.error |= AXIS_ERROR_UNDER_VOLTAGE
        else:
            ax.undervolt_cnt = 0

        up_ms = max(0.0, (t0 - self._boot_t) * 1000.0)
        rem = dt
        cur_t = t0

        # Boot dead_timer wait -> auto-arms deadstop_calibrate at 0x0800e3b4.
        if not ax.deadstop_found and up_ms < ax.dead_timer:
            ax.deadstop_calibrate = True
            wait_s = (ax.dead_timer - up_ms) / 1000.0
            span = min(rem, wait_s)
            ax.vel = 0.0
            rem -= span
            cur_t += span
            if rem <= 1e-12:
                return

        # Automatic downward deadstop stall search at dead_speed (-2000 counts/s).
        if ax.deadstop_calibrate and not ax.deadstop_found:
            ax.control_mode = 2
            ax.hold_zero = False
            ax.charge_pump = 0.0
            ax.vel_ramp_enable = False
            ax.sim_rpm = 0.0
            ax.vel_setpoint = ax.dead_speed
            speed = abs(ax.dead_speed)
            dist = max(0.0, ax.pos - ax.trav_lower_lim)
            if speed > 0.0:
                homing_t = dist / speed
                span = min(rem, homing_t)
                ax.pos -= speed * span
                ax.vel = ax.dead_speed
                rem -= span
                cur_t += span
                if ax.pos <= ax.trav_lower_lim + 1e-6:
                    ax.pos = ax.trav_lower_lim
                    ax.vel = 0.0
                    ax.deadstop_found = True
                    ax.deadstop_calibrate = False
                    # Double bug at 0x0800e42c..0x0800e478: vel_setpoint=0 leaves shaft at 0.
                    ax.control_mode = 3
                    ax.pos_setpoint = ax.dead_lift
                    ax.vel_setpoint = 0.0
                    ax.vel_ramp_enable = False
            if rem <= 1e-12:
                return

        # Exact tick-1 ordering: Axis::do_checks() runs BEFORE Controller::update().
        if (
            whole_ticks >= 1
            and ax.control_mode <= 2
            and ax.charge_pump_enable
            and not ax.deadstop_calibrate
            and ax.charge_pump >= CHARGE_PUMP_TICKS
            and not ax.hold_zero
        ):
            ax.hold_zero = True
            ax.vel_setpoint = 0.0
            ax.vel = 0.0
            ax.sim_rpm = 0.0
            # Controller::update() still clears charge_pump when parking == True.
            if ax.parking:
                ax.charge_pump = 0.0

        # P 1 active decay (8 kHz) until vel_limit < 2000.0.
        if ax.pausing:
            rem_ticks = whole_ticks
            used = self._advance_p1_decay(ax, rem_ticks)
            span = min(rem, used / CONTROL_HZ)
            rem -= span
            if ax.pausing or rem <= 1e-12:
                return

        # Hold-zero latch enforcement (Axis::do_checks 0x0800e47e calls set_vel_setpoint(0, 0)).
        if ax.hold_zero and not ax.deadstop_calibrate:
            ax.control_mode = 2
            ax.vel_setpoint = 0.0
            ax.vel = 0.0
            ax.sim_rpm = 0.0
            if ax.parking:
                ax.charge_pump = 0.0
                stop_pos = ax.trav_lower_lim + ax.dead_lift + PARK_STOP_MARGIN
                if ax.pos <= stop_pos:
                    post_ticks = int(math.floor(rem * CONTROL_HZ + 1e-9))
                    if post_ticks > 0:
                        ax.vel_integrator_current *= PARK_INTEGRATOR_DECAY ** post_ticks
                    if abs(ax.vel_integrator_current) < 1.0:
                        ax.parking = False
            elif ax.control_mode >= 2:
                ax.charge_pump += rem * CONTROL_HZ
            return

        # Charge-pump timeout inside segment for control_mode == 2 without parking.
        if (
            ax.control_mode == 2
            and ax.charge_pump_enable
            and not ax.deadstop_calibrate
            and not ax.parking
        ):
            ticks_left = max(0.0, CHARGE_PUMP_TICKS - ax.charge_pump)
            latch_dt = ticks_left / CONTROL_HZ
            active_dt = min(rem, latch_dt)
            self._integrate_velocity_mode(ax, active_dt)
            ax.charge_pump += active_dt * CONTROL_HZ
            if rem >= latch_dt and ax.charge_pump >= CHARGE_PUMP_TICKS - 1e-6:
                ax.hold_zero = True
                ax.vel_setpoint = 0.0
                ax.vel = 0.0
                ax.sim_rpm = 0.0
                ax.charge_pump += (rem - active_dt) * CONTROL_HZ
            return

        if ax.parking:
            ax.charge_pump = 0.0
            self._integrate_park(ax, rem)
            return

        if ax.control_mode == 3:
            self._integrate_position_mode(ax_idx, ax, rem)
            return

        self._integrate_velocity_mode(ax, rem)

    def _integrate_velocity_mode(self, ax: AxisState, dt: float) -> None:
        if dt <= 0.0:
            return
        if math.isnan(ax.vel_setpoint):
            ax.vel = math.nan
            return
        if ax.a_target_pos is not None:
            err = ax.a_target_pos - ax.pos
            if ax.vgain <= 0.0:
                ax.vel = 0.0
                return
            lim = ax.vel_limit
            v_des = _clamp(ax.vgain * err, -lim, lim)
            if abs(ax.vgain * err) > lim and math.isfinite(lim) and lim > 0.0:
                t_lin = (abs(err) - lim / ax.vgain) / lim
                if dt <= t_lin:
                    step = math.copysign(lim * dt, err)
                    ax.pos += step
                    ax.vel = math.copysign(lim, err)
                    self._apply_travel_bounds(ax)
                    return
                ax.pos += math.copysign(lim * t_lin, err)
                dt -= t_lin
                err = ax.a_target_pos - ax.pos
            ax.pos = ax.a_target_pos - err * math.exp(-ax.vgain * dt)
            ax.vel = _clamp(ax.vgain * (ax.a_target_pos - ax.pos), -lim, lim)
            self._apply_travel_bounds(ax)
            return
        vel = _clamp(ax.vel_setpoint, -ax.vel_limit, ax.vel_limit)
        ax.vel = vel
        ax.pos += vel * dt
        self._apply_travel_bounds(ax)

    def _integrate_park(self, ax: AxisState, dt: float) -> None:
        if dt <= 0.0:
            return
        stop_pos = ax.trav_lower_lim + ax.dead_lift + PARK_STOP_MARGIN
        if ax.pos <= stop_pos:
            self._finish_park(ax, dt)
            return
        v_cap = min(abs(ax.vel_setpoint), ax.vel_limit)
        if v_cap <= 0.0:
            ax.vel = 0.0
            return
        taper_pos = ax.trav_lower_lim + v_cap / PARK_TAPER_SLOPE
        rem = dt
        if ax.pos > taper_pos:
            lin_dt = (ax.pos - taper_pos) / v_cap
            span = min(rem, lin_dt)
            ax.pos -= v_cap * span
            ax.vel = -v_cap
            rem -= span
            if rem <= 1e-12:
                return
        dist = max(0.0, ax.pos - ax.trav_lower_lim)
        stop_dist = max(1e-6, stop_pos - ax.trav_lower_lim)
        if dist > stop_dist:
            taper_dt = math.log(dist / stop_dist) / PARK_TAPER_SLOPE
            span = min(rem, taper_dt)
            new_dist = dist * math.exp(-PARK_TAPER_SLOPE * span)
            ax.pos = ax.trav_lower_lim + new_dist
            ax.vel = -PARK_TAPER_SLOPE * new_dist
            rem -= span
        if ax.pos <= stop_pos + 1e-6:
            ax.pos = min(ax.pos, stop_pos)
            self._finish_park(ax, rem)

    def _finish_park(self, ax: AxisState, rem_dt: float) -> None:
        ax.control_mode = 2
        ax.vel_setpoint = 0.0
        ax.vel = 0.0
        ax.hold_zero = True
        ax.pausing = False
        ticks = int(math.floor(rem_dt * CONTROL_HZ + 1e-9))
        if ticks > 0:
            ax.vel_integrator_current *= PARK_INTEGRATOR_DECAY ** ticks
        if abs(ax.vel_integrator_current) < 1.0:
            ax.parking = False

    def _integrate_position_mode(self, ax_idx: int, ax: AxisState, dt: float) -> None:
        if dt <= 0.0:
            return
        target = ax.pos_setpoint
        v_set = ax.vel_setpoint
        if ax.lift_state == 1.0:
            ax.charge_pump = 0.0
        else:
            ax.charge_pump += dt * CONTROL_HZ
        if v_set == 0.0:
            ax.vel = 0.0
            return
        p_vel = (target - ax.pos) * ax.pos_gain
        # Exact Bug 2 (0x08010364): magnitude comparison keeps v_set's sign!
        if abs(p_vel) > abs(v_set):
            vel_des = _clamp(v_set, -ax.vel_limit, ax.vel_limit)
            if p_vel < 0.0 and v_set > 0.0:
                self._record_violation(
                    "runaway_up_violation",
                    ax_idx,
                    f"P3 sign bug: pos={ax.pos:.1f} > 1.2*target={1.2 * target:.1f}, vel_des=+{vel_des:.1f}",
                )
                upper = ax.trav_upper_lim + TRAV_UPPER_BOUNCE
                if ax.pos < upper and vel_des > 0.0:
                    ax.pos = min(upper, ax.pos + vel_des * dt)
                ax.vel = -BOUNCE_VEL if ax.pos >= upper else vel_des
                if ax.pos >= upper:
                    ax.charge_pump = 0.0
                return
            speed = abs(vel_des)
            knee = target - math.copysign(speed / max(ax.pos_gain, 1e-6), v_set)
            dist_to_knee = abs(knee - ax.pos)
            t_lin = dist_to_knee / speed if speed > 0.0 else math.inf
            span = min(dt, t_lin)
            ax.pos += math.copysign(speed * span, vel_des)
            ax.vel = vel_des
            rem = dt - span
            if rem <= 1e-12:
                self._check_lift_done(ax)
                return
            err = target - ax.pos
            ax.pos = target - err * math.exp(-ax.pos_gain * rem)
            ax.vel = _clamp((target - ax.pos) * ax.pos_gain, -ax.vel_limit, ax.vel_limit)
            self._check_lift_done(ax)
            return

        err = target - ax.pos
        ax.pos = target - err * math.exp(-ax.pos_gain * dt)
        ax.vel = _clamp((target - ax.pos) * ax.pos_gain, -ax.vel_limit, ax.vel_limit)
        self._check_lift_done(ax)

    def _check_lift_done(self, ax: AxisState) -> None:
        if ax.lift_state == 1.0:
            center = 0.5 * ax.trav_upper_lim * ax.travel
            if (center - LIFT_DONE_TOL) <= ax.pos <= (center + LIFT_DONE_TOL):
                ax.lift_state = 2.0

    def _apply_travel_bounds(self, ax: AxisState) -> None:
        lower = ax.trav_lower_lim + TRAV_LOWER_BOUNCE
        upper = ax.trav_upper_lim + TRAV_UPPER_BOUNCE
        if ax.pos <= lower:
            ax.pos = lower
            ax.vel = BOUNCE_VEL
            ax.charge_pump = 0.0
        elif ax.pos >= upper:
            ax.pos = upper
            ax.vel = -BOUNCE_VEL
            ax.charge_pump = 0.0

    def step_to(self, now: float | None = None) -> None:
        """Lazily advance both axes to virtual timestamp ``now``."""
        with self._lock:
            target_t = self.clock.now() if now is None else float(now)
            dt = target_t - self._last_t
            if dt <= 0.0:
                return
            t0 = self._last_t
            self._last_t = target_t
            self._update_brake_clamp()
            for idx, ax in enumerate(self.axes):
                self._step_axis_segment(idx, ax, dt, t0)

    def feed(self, data: bytes) -> list[bytes]:
        """Process raw bytes with zero ticks between lines in the same packet."""
        with self._lock:
            self.step_to(self.clock.now())
            self._rx_buf.extend(data)
            lines = tokenize_wire_stream(self._rx_buf)
            replies: list[bytes] = []
            for raw_line in lines:
                text = strip_comment_and_verify_checksum(raw_line)
                if not text:
                    continue
                reply = self._dispatch_line(text)
                if reply is not None:
                    replies.append(reply)
            return replies

    def _dispatch_line(self, line: str) -> bytes | None:
        # c8 is the only command accepted when the serial lock mismatches.
        mc = _C_LOWER_RE.match(line)
        if mc is not None:
            if int(mc.group(1)) == 8:
                return f"D1 T999 0 {self.serial_dec}\r\n".encode("ascii")
            return None

        if self.serial_lock_target is not None and self.serial_dec != self.serial_lock_target:
            return None

        head = line[0]
        if head == "G":
            return self._cmd_g(line)
        if head == "P":
            return self._cmd_p(line)
        if head == "A":
            return self._cmd_a(line)
        if head == "T":
            return self._cmd_t(line)
        if head == "E":
            return self._cmd_e(line)
        if head == "x":
            return self._cmd_x(line)
        if head == "C":
            return self._cmd_c_upper(line)
        return None

    def _cmd_g(self, line: str) -> None:
        m = _G_RE.match(line)
        if m is None:
            return
        toks = (m.group(1) or "").split()
        # G %u %f1 %f2 %f3 %f4 %f5 %f6 (defaults from 0x0802060c).
        defaults = [0.0, 15.0, 40.0, 0.0, 0.0, 0.0]
        vals = list(defaults)
        for i, tok in enumerate(toks[1:7]):
            parsed = _parse_c_float(tok)
            if parsed is None:
                break
            vals[i] = parsed
        vel_pct, accel_pct, gain_pct, resp_pct, rpm_pct, travel_pct = vals
        vel_pct = _clamp(vel_pct, 0.0, 100.0)
        accel_pct = _clamp(accel_pct, 10.0, 100.0)
        gain_pct = _clamp(gain_pct, 0.0, 100.0)
        resp_pct = _clamp(resp_pct, 1.0, 100.0)
        rpm_pct = _clamp(rpm_pct, 0.0, 100.0)
        # Verified at 0x080206bc: travel_pct clamped to [20.0, 100.0] -> [0.20, 1.00].
        travel_pct = _clamp(travel_pct, 20.0, 100.0)

        for idx, ax in enumerate(self.axes):
            if vel_pct == 0.0:
                vel_limit = math.inf
                self._record_violation(
                    "inf_vel_violation",
                    idx,
                    f"G vel_pct=0 produced vel_limit=+Inf via vdiv.f32 (0x0802068a)",
                )
            else:
                vel_limit = _f32(_f32(_f32(ax.turns / 60.0) / _f32(vel_pct * _f32(0.01))) * ax.cpr)
            ax.vel_limit = vel_limit
            ax.accel = _f32(_f32(accel_pct * _f32(1.125)) * ax.cpr)
            ax.vgain = _f32(gain_pct * _INV_22)
            ax.resp_gain = _f32(resp_pct * _RESP_SCALE)
            ax.rpm_gain = _f32(rpm_pct * _RPM_GAIN_SCALE)
            ax.travel = _f32(travel_pct * _f32(0.01))

    def _cmd_p(self, line: str) -> None:
        m = _P_RE.match(line)
        if m is None:
            return
        sub = int(m.group(1))
        if sub == 0:
            for ax in self.axes:
                ax.hold_zero = False
                ax.rpm_enable = True
        elif sub == 1:
            for ax in self.axes:
                ax.pausing = True
                ax.rpm_enable = False
                ax.lift_state = 0.0
                ax.a_target_pos = None
        elif sub == 2:
            for ax in self.axes:
                ax.hold_zero = False
                ax.pausing = False
                ax.lift_state = 0.0
                ax.rpm_enable = False
                ax.control_mode = 2
                ax.a_target_pos = None
                ax.vel_setpoint = -0.1 * ax.trav_upper_lim
                ax.parking = True
        elif sub == 3:
            for idx, ax in enumerate(self.axes):
                ax.hold_zero = False
                ax.pausing = False
                ax.parking = False
                ax.lift_state = 1.0
                ax.lift_hijacked = False
                ax.vel_ramp_enable = False
                ax.control_mode = 3
                ax.a_target_pos = None
                # Bug at 0x08020b20 vs 0x08020b64: rpm_enable only set on axis0.
                if idx == 0:
                    ax.rpm_enable = True
                target = 0.5 * ax.trav_upper_lim * ax.travel
                ax.pos_setpoint = target
                ax.vel_setpoint = 0.2 * target
                if ax.pos > target + (ax.vel_setpoint / max(ax.pos_gain, 1e-6)):
                    self._record_violation(
                        "runaway_up_violation",
                        idx,
                        f"P3 invoked above 1.2*target ({ax.pos:.1f} > {1.2 * target:.1f})",
                    )

    def _cmd_a(self, line: str) -> bytes | None:
        m = _A_RE.match(line)
        if m is None:
            return None
        global_axis = int(m.group(1))
        raw_pos = _parse_c_float(m.group(2))
        if raw_pos is None:
            return None
        ax_idx = self._axis_for_global_id(global_axis)
        if ax_idx is None:
            # Legacy 14-arg A (e.g. "A 32767 32767 ...") is silently dropped here.
            return None
        ax = self.axes[ax_idx]
        if ax.deadstop_calibrate:
            return None
        if ax.lift_state == 1.0:
            ax.lift_hijacked = True

        # A resets charge_pump and forces enable, but NEVER clears hold_zero.
        ax.charge_pump = 0.0
        ax.charge_pump_enable = True
        ax.rpm_enable = True
        ax.vel_ramp_enable = True
        ax.vel_ramp_rate = ax.accel
        ax.control_mode = 2
        ax.parking = False

        pos_target = raw_pos * (2.0 ** (-ax.input_bitrate)) * ax.trav_upper_lim * ax.travel
        if math.isnan(raw_pos) or math.isnan(pos_target):
            ax.a_target_pos = None
            ax.vel_setpoint = math.nan
            ax.current_ff = math.nan
            self._record_violation(
                "nan_setpoint_violation",
                ax_idx,
                f"A {global_axis} {m.group(2)} propagated NaN into vel_setpoint",
            )
            return f"D1 T1010 0 {global_axis} nan nan\r\n".encode("ascii")

        ax.a_target_pos = pos_target
        pos_err = pos_target - ax.pos
        vel_cmd = _clamp(ax.vgain * pos_err, -ax.vel_limit, ax.vel_limit)
        bump_idx = BUMP_INDEX_BY_GLOBAL_AXIS.get(global_axis, 0)
        bump = _clamp(self.axes[0].bumps[bump_idx], -4.0, 4.0)
        ff_cap = 0.8 * ax.current_cont
        ax.current_ff = _clamp(bump * 4.0 + ax.resp_gain * pos_err * 0.0001, -ff_cap, ff_cap)
        ax.vel_setpoint = vel_cmd

        pct = math.inf if ax.pos == 0.0 else (ax.trav_upper_lim / ax.pos) * 100.0
        return f"D1 T1010 0 {global_axis} {pct:.0f} {ax.vel:.0f}\r\n".encode("ascii")

    def _cmd_t(self, line: str) -> None:
        m = _T_RE.match(line)
        if m is None:
            return
        sub = int(m.group(1))
        toks = (m.group(2) or "").split()
        if sub == 48 and toks:
            rpm = _parse_c_float(toks[0])
            if rpm is None:
                return
            val = rpm if 500.0 <= rpm <= 18000.0 else 0.0
            for ax in self.axes:
                ax.sim_rpm = val
        elif sub == 100:
            for i in range(4):
                parsed = _parse_c_float(toks[i]) if i < len(toks) else 0.0
                if parsed is not None:
                    self.axes[0].bumps[i] = _clamp(parsed, -4.0, 4.0)

    def _cmd_e(self, line: str) -> None:
        m = _E_RE.match(line)
        if m is None:
            return
        sub = int(m.group(1))
        val = _parse_c_float(m.group(2))
        if sub != 2 or val is None:
            return
        throttle = (val * 20.0 + 5.0) if 0.0 <= val <= 1.0 else 0.0
        for ax in self.axes:
            ax.throttle = throttle

    def _cmd_x(self, line: str) -> bytes | None:
        m = _X_RE.match(line)
        if m is None:
            return None
        ax_idx = int(m.group(1))
        if ax_idx not in (0, 1):
            return f"invalid motor {ax_idx}\r\n".encode("ascii")
        toks = (m.group(2) or "").split()
        pos_u16 = _parse_c_float(toks[0]) if len(toks) >= 1 else 0.0
        speed_rpm = _parse_c_float(toks[1]) if len(toks) >= 2 else 500.0
        if pos_u16 is None or speed_rpm is None:
            return None
        ax = self.axes[ax_idx]
        # Broken x (0x0802169c): overwrites vel_limit in RPM units and passes vel_setpoint=0.
        ax.vel_limit = (speed_rpm / 60.0) * ax.cpr
        ax.control_mode = 3
        ax.pos_setpoint = ax.trav_upper_lim * (2.0 ** -16) * pos_u16
        ax.vel_setpoint = 0.0
        ax.vel_ramp_enable = False
        ax.a_target_pos = None
        return f"D1 T1010 0 {ax_idx + 1} {ax.pos:.0f} {ax.vel:.0f}\r\n".encode("ascii")

    def _cmd_c_upper(self, line: str) -> bytes | None:
        m = _C_UPPER_RE.match(line)
        if m is None:
            return None
        sub = int(m.group(1))
        toks = (m.group(2) or "").split()
        if sub in (2, 3, 4, 7, 8):
            if not toks:
                return None
            try:
                ax_idx = int(toks[0])
            except ValueError:
                return None
            if ax_idx not in (0, 1):
                self._record_violation(
                    "oob_axis_violation",
                    ax_idx,
                    f"C {sub} {ax_idx} out-of-bounds axis index (firmware has no bounds check)",
                )
                return None
            ax = self.axes[ax_idx]
            if sub == 7:
                return (
                    f"D1 T1000 0 {ax_idx} {self.vbus_voltage:.2f} {ax.ibus_total_a:.2f} "
                    f"{ax.iq_measured:.2f} {ax.inv_temp_c:.2f} {ax.pos:.0f} {ax.vel:.0f}\r\n"
                ).encode("ascii")
            if sub == 8:
                did_idx = DRIVE_ID_ENCODE.get(ax.drive_id, 0)
                return (
                    f"D1 T1001 0 {ax.pole_pairs} {ax.cpr} {ax.use_index} "
                    f"{int(ax.duty_cycle_time)} {int(ax.dc_bus_overvoltage_trip_level)} "
                    f"{int(ax.pitch)} {int(ax.current_peak)} {ax.current_lim_tolerance:.2f} "
                    f"{int(ax.dead_current)} {int(ax.dead_lift)} {ax.encoder_pre_calibrated} "
                    f"{ax.motor_pre_calibrated} {did_idx} {int(ax.stroke)}\r\n"
                ).encode("ascii")
            if sub == 3:
                ax.current_state = 3
            elif sub == 2 and len(toks) >= 8:
                ax.pole_pairs = int(float(toks[1]))
                ax.cpr = int(float(toks[2]))
                ax.use_index = int(float(toks[3]))
                ax.duty_cycle_time = float(toks[4])
                ax.dc_bus_overvoltage_trip_level = float(toks[5])
                ax.current_peak = float(toks[6])
                ax.current_cont = 0.5 * ax.current_peak
                ax.current_lim_tolerance = float(toks[7])
            elif sub == 4 and len(toks) >= 8:
                ax.pitch = float(toks[1])
                ax.dead_current = float(toks[2])
                ax.dead_lift = float(toks[3])
                ax.stroke = float(toks[4])
                ax.encoder_pre_calibrated = int(float(toks[5]))
                ax.motor_pre_calibrated = int(float(toks[6]))
                ax.drive_id = DRIVE_ID_DECODE.get(int(float(toks[7])), ax.drive_id)
                ax.dead_timer = 10000.0
                ax.trav_upper_lim = ax.cpr * (ax.stroke / max(ax.pitch, 1e-6))
                ax.pos_gain = 4.0
                ax.control_mode = 3
        elif sub == 1:
            self.axes[0].current_state = 1
        return None


class FakeCDCSerial:
    """Non-blocking fileno()-backed CDC adapter over socketpair or POSIX PTY."""

    def __init__(self, fd_or_sock: socket.socket | int, *, slave_path: str | None = None) -> None:
        self._sock = fd_or_sock if isinstance(fd_or_sock, socket.socket) else None
        self._fd = None if isinstance(fd_or_sock, socket.socket) else int(fd_or_sock)
        self.slave_path = slave_path
        self._closed = False
        if self._sock is not None:
            self._sock.setblocking(False)
        elif self._fd is not None:
            os.set_blocking(self._fd, False)

    def fileno(self) -> int:
        if self._sock is not None:
            return self._sock.fileno()
        assert self._fd is not None
        return self._fd

    @property
    def in_waiting(self) -> int:
        if self._closed:
            return 0
        try:
            buf = fcntl.ioctl(self.fileno(), termios.FIONREAD, struct.pack("i", 0))
            return struct.unpack("i", buf)[0]
        except OSError:
            return 0

    def read(self, size: int = 4096) -> bytes:
        if self._closed:
            return b""
        try:
            if self._sock is not None:
                return self._sock.recv(size)
            assert self._fd is not None
            return os.read(self._fd, size)
        except (BlockingIOError, InterruptedError):
            return b""
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EIO):
                return b""
            raise

    def write(self, data: bytes) -> int:
        if self._closed:
            raise OSError("CDC stream closed")
        if self._sock is not None:
            return self._sock.send(data)
        assert self._fd is not None
        return os.write(self._fd, data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._sock is not None:
            self._sock.close()
        elif self._fd is not None:
            os.close(self._fd)


class FakeODriveCluster:
    """Three-board simulator behind a loopback UDP fanout socket and a fileno() CDC stream."""

    def __init__(
        self,
        clock: FakeClock | None = None,
        cdc_board_id: int = 120,
        use_socketpair: bool = True,
        *,
        booted: bool = True,
    ) -> None:
        self.clock = clock if clock is not None else FakeClock()
        self.boards: dict[int, FakeODrive048Board] = {
            did: FakeODrive048Board(did, serial_dec, self.clock, booted=booted)
            for did, serial_dec in BOARD_SPECS
        }
        if cdc_board_id not in self.boards:
            raise ValueError(f"Unknown cdc_board_id: {cdc_board_id}")
        self.cdc_board_id = cdc_board_id
        self.cdc_board = self.boards[cdc_board_id]

        self.udp_drop_replies = False
        self.udp_dead = False
        self._rx_lock = threading.Lock()
        self.udp_rx_log: list[tuple[float, bytes]] = []

        self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp_sock.bind(("127.0.0.1", 0))
        self._udp_sock.setblocking(False)
        self.udp_port: int = self._udp_sock.getsockname()[1]

        self._cdc_server_sock: socket.socket | None = None
        self._cdc_server_fd: int | None = None
        if use_socketpair:
            client_sock, server_sock = socket.socketpair()
            server_sock.setblocking(False)
            self._cdc_server_sock = server_sock
            self.cdc = FakeCDCSerial(client_sock)
        else:
            master_fd, slave_fd = os.openpty()
            attrs = termios.tcgetattr(slave_fd)
            attrs[0] = attrs[1] = attrs[3] = 0
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
            os.set_blocking(master_fd, False)
            self._cdc_server_fd = master_fd
            self.cdc = FakeCDCSerial(slave_fd, slave_path=os.ttyname(slave_fd))

        self._cdc_alive = True
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _cdc_server_fileno(self) -> int:
        if self._cdc_server_sock is not None:
            return self._cdc_server_sock.fileno()
        assert self._cdc_server_fd is not None
        return self._cdc_server_fd

    def _serve(self) -> None:
        while not self._stop.is_set():
            fds: list[object] = [self._udp_sock]
            if self._cdc_alive:
                fds.append(self._cdc_server_fileno())
            try:
                readable, _, _ = select.select(fds, [], [], 0.02)
            except (OSError, ValueError):
                break
            for item in readable:
                if item is self._udp_sock:
                    self._handle_udp()
                else:
                    self._handle_cdc()

    def _handle_udp(self) -> None:
        try:
            data, addr = self._udp_sock.recvfrom(4096)
        except OSError:
            return
        with self._rx_lock:
            self.udp_rx_log.append((self.clock.now(), data))
        if self.udp_dead:
            return
        for did in (120, 121, 122):
            for reply in self.boards[did].feed(data):
                if not self.udp_drop_replies:
                    try:
                        self._udp_sock.sendto(reply, addr)
                    except OSError:
                        pass

    def _handle_cdc(self) -> None:
        try:
            if self._cdc_server_sock is not None:
                data = self._cdc_server_sock.recv(4096)
            else:
                assert self._cdc_server_fd is not None
                data = os.read(self._cdc_server_fd, 4096)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self._cdc_alive = False
            return
        if not data:
            self._cdc_alive = False
            return
        for reply in self.cdc_board.feed(data):
            try:
                if self._cdc_server_sock is not None:
                    self._cdc_server_sock.sendall(reply)
                else:
                    assert self._cdc_server_fd is not None
                    os.write(self._cdc_server_fd, reply)
            except OSError:
                break

    def all_positions(self) -> dict[int, float]:
        now = self.clock.now()
        out: dict[int, float] = {}
        for did, g_axes in ((120, (1, 2)), (121, (3, 4)), (122, (5, 6))):
            board = self.boards[did]
            board.step_to(now)
            out[g_axes[0]] = board.axes[0].pos
            out[g_axes[1]] = board.axes[1].pos
        return out

    def all_down(self, tol: float = 250.0) -> bool:
        return all(pos <= tol for pos in self.all_positions().values())

    def violations(self) -> list[Violation]:
        out: list[Violation] = []
        for did in (120, 121, 122):
            out.extend(self.boards[did].violations())
        return out

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)
        for board in self.boards.values():
            board.close()
        self.cdc.close()
        if self._cdc_server_sock is not None:
            self._cdc_server_sock.close()
        if self._cdc_server_fd is not None:
            os.close(self._cdc_server_fd)
        self._udp_sock.close()

    def __enter__(self) -> FakeODriveCluster:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
