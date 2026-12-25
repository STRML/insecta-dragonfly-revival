#!/usr/bin/env python3
"""
Property tests for gui/kinematics.py: deterministic sweeps over hundreds of poses and actuator positions.

Each property is checked against geometry worked out here from the anchor points alone (leg lengths, rigid-body distances,
elevation angles), never against the solver's own opinion of itself.
"""

from __future__ import annotations

import itertools
import json
import math
import os
import queue
import random
import sys
import unittest
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests import hw_guard  # noqa: E402

hw_guard.install()
os.environ["INSECTA_NO_HARDWARE"] = "1"

from gui import kinematics as kin  # noqa: E402
from gui import server  # noqa: E402

POSITION_TOL_MM = 0.05  # compute_ik rounds lengths to 0.01 mm
ANGLE_TOL_DEG = 0.01
MIRROR = (1, 0, 5, 4, 3, 2)  # Left-right mirror image of axes 1..6
THIRD_TURN = (4, 5, 0, 1, 2, 3)  # Axis i of a rig turned 120 degrees about Z is axis THIRD_TURN[i] of the original


def setUpModule() -> None:
    server.RIG.shutdown()


def single_dof_poses() -> Iterator[dict[str, float]]:
    for name, (lo, hi) in kin.POSE_LIMITS.items():
        for step in range(-8, 9):
            yield {name: hi * step / 8 if step > 0 else -lo * step / 8}


def random_poses(seed: int, count: int, scale: float = 1.0) -> list[dict[str, float]]:
    rng = random.Random(seed)
    return [{k: scale * rng.uniform(lo, hi) for k, (lo, hi) in kin.POSE_LIMITS.items()} for _ in range(count)]


def largest_gap(a: Sequence[Sequence[float]], b: Sequence[Sequence[float]]) -> float:
    return max(math.dist(p, q) for p, q in zip(a, b, strict=True))


def leg_lengths(plat_world: Sequence[Sequence[float]]) -> list[float]:
    return [math.dist(p, b) for p, b in zip(plat_world, kin.BASE_PTS, strict=True)]


def lowest_elevation_deg(plat_world: Sequence[Sequence[float]]) -> float:
    return min(math.degrees(math.asin(p[2] / math.dist(p, b))) for p, b in zip(plat_world, kin.BASE_PTS, strict=True))


def assert_all_finite(test: unittest.TestCase, result: dict[str, Any]) -> None:
    json.dumps(result, allow_nan=False)
    test.assertEqual((len(result["plat_world"]), {len(p) for p in result["plat_world"]}), (6, {3}))


def assert_rigid(test: unittest.TestCase, plat_world: Sequence[Sequence[float]]) -> None:
    for i, j in itertools.combinations(range(6), 2):
        test.assertAlmostEqual(math.dist(plat_world[i], plat_world[j]), math.dist(kin.PLAT_PTS[i], kin.PLAT_PTS[j]), delta=0.03)


class TestInverseKinematics(unittest.TestCase):
    def test_zero_pose_is_level_and_centered(self) -> None:
        ik = kin.compute_ik({})
        self.assertEqual((ik["u16"], ik["clamped"]), ([32768] * 6, False))
        self.assertEqual({p[2] for p in ik["plat_world"]}, {round(kin.NOMINAL_Z, 2)})
        self.assertEqual(ik["lengths_mm"], [1025.0] * 6)
        self.assertAlmostEqual(kin.FULL_STROKE_MM, 512.695, places=3)

    def test_lengths_and_u16_describe_the_drawn_platform(self) -> None:
        for pose in [*single_dof_poses(), *random_poses(1, 300)]:
            ik = kin.compute_ik(pose)
            assert_rigid(self, ik["plat_world"])
            for drawn, length, u16 in zip(leg_lengths(ik["plat_world"]), ik["lengths_mm"], ik["u16"], strict=True):
                self.assertAlmostEqual(drawn, length, delta=0.02)
                self.assertAlmostEqual(kin.axes_to_lengths([u16] * 6)[0], length, delta=0.01)

    def test_axis_signs_match_the_rig(self) -> None:
        """+surge is forward, +sway right, +heave up. Positive roll lowers the right side, pitch lifts the front, yaw turns left."""
        def moved(**pose: float) -> tuple[float, ...]:
            points = kin.compute_ik(pose)["plat_world"]
            return tuple(sum(p[k] for p in points) / 6 for k in range(3))
        x, y, z = moved()
        for name, axis in (("sway", 0), ("surge", 1), ("heave", 2)):
            shift = [a - b for a, b in zip(moved(**{name: 40.0}), (x, y, z), strict=True)]
            self.assertAlmostEqual(shift[axis], 40.0, delta=0.02)
        level = kin.compute_ik({})["plat_world"]
        rolled, pitched, yawed = (kin.compute_ik({k: 5.0})["plat_world"] for k in ("roll", "pitch", "yaw"))
        for before, roll, pitch, yaw in zip(level, rolled, pitched, yawed, strict=True):
            self.assertEqual(roll[2] < before[2], before[0] > 0)
            self.assertEqual(pitch[2] > before[2], before[1] > 0)
            self.assertGreater(before[0] * yaw[1] - before[1] * yaw[0], 0)

    def test_left_right_mirror_symmetry(self) -> None:
        for pose in [*single_dof_poses(), *random_poses(2, 200)]:
            mirrored = {k: -v if k in ("sway", "roll", "yaw") else v for k, v in pose.items()}
            ik, other = kin.compute_ik(pose), kin.compute_ik(mirrored)
            self.assertEqual(ik["clamped"], other["clamped"])
            for i, j in enumerate(MIRROR):
                self.assertAlmostEqual(ik["lengths_mm"][i], other["lengths_mm"][j], delta=0.011, msg=str(pose))

    def test_pitch_and_surge_move_mirrored_legs_together(self) -> None:
        for pose in random_poses(3, 100):
            lengths = kin.compute_ik({k: pose[k] for k in ("pitch", "surge", "heave")})["lengths_mm"]
            for i, j in enumerate(MIRROR):
                self.assertAlmostEqual(lengths[i], lengths[j], delta=0.011)

    def test_yaw_alternates_long_and_short_legs(self) -> None:
        for step in range(1, 17):
            left, right = (kin.compute_ik({"yaw": sign * step})["lengths_mm"] for sign in (1.0, -1.0))
            for lengths in (left, right):
                for legs in (lengths[0::2], lengths[1::2]):
                    self.assertLess(max(legs) - min(legs), 0.011)
            self.assertAlmostEqual(left[0], right[1], delta=0.011)
            self.assertGreater(abs(left[0] - left[1]), step)

    def test_a_third_of_a_turn_only_renumbers_the_legs(self) -> None:
        c, s = math.cos(math.radians(120)), math.sin(math.radians(120))
        for pose in random_poses(4, 100):
            x, y = pose["sway"] * 0.7, pose["surge"] * 0.7
            shared = {"heave": pose["heave"] * 0.5, "yaw": pose["yaw"] * 0.5}
            before = kin.compute_ik({"sway": x, "surge": y, **shared})
            after = kin.compute_ik({"sway": c * x - s * y, "surge": s * x + c * y, **shared})
            self.assertFalse(before["clamped"] or after["clamped"])
            for i, j in enumerate(THIRD_TURN):
                self.assertAlmostEqual(before["lengths_mm"][i], after["lengths_mm"][j], delta=0.011)

    def test_heave_raises_every_leg_monotonically(self) -> None:
        sweep = [kin.compute_ik({"heave": float(h)}) for h in range(-120, 121, 2)]
        for low, high in itertools.pairwise(sweep):
            self.assertFalse(low["clamped"] or high["clamped"])
            for key in ("lengths_mm", "u16"):
                self.assertTrue(all(b > a for a, b in zip(low[key], high[key], strict=True)), key)

    def test_out_of_range_poses_stay_inside_stroke_and_elevation(self) -> None:
        corners = [dict(zip(kin.POSE_LIMITS, c, strict=True)) for c in itertools.product((-1e6, 0.0, 1e6), repeat=6)]
        self.assertEqual(len(corners), 729)
        clamped = 0
        for pose in [*corners, *random_poses(5, 300, scale=50.0)]:
            ik = kin.compute_ik(pose)
            assert_all_finite(self, ik)
            clamped += ik["clamped"]
            for length in ik["lengths_mm"]:
                norm = (length - kin.MIN_LENGTH_MM) / kin.FULL_STROKE_MM
                self.assertTrue(0.05 - 1e-4 <= norm <= 0.95 + 1e-4, (pose, norm))
            self.assertGreaterEqual(lowest_elevation_deg(ik["plat_world"]), kin.MIN_ELEVATION_DEG - 0.01, pose)
        self.assertGreater(clamped, 500)
        self.assertTrue(kin.compute_ik(dict.fromkeys(kin.POSE_LIMITS, 1e6))["clamped"])

    def test_clamping_keeps_the_direction_and_gives_up_as_little_as_possible(self) -> None:
        pose = {k: hi for k, (_, hi) in kin.POSE_LIMITS.items()}
        ik = kin.compute_ik(pose)
        self.assertTrue(ik["clamped"])
        got = kin.compute_fk(ik["lengths_mm"])["pose"]
        shares = [got[k] / pose[k] for k in pose]
        self.assertLess(max(shares) - min(shares), 0.001, "Every axis must be scaled by the same share")
        self.assertTrue(kin.compute_ik({k: v * (shares[0] + 0.002) for k, v in pose.items()})["clamped"])
        self.assertFalse(kin.compute_ik({k: v * (shares[0] - 0.002) for k, v in pose.items()})["clamped"])

    def test_non_numbers_are_refused(self) -> None:
        for bad in (math.nan, math.inf, -math.inf, True, "x"):
            with self.assertRaises(ValueError):
                kin.compute_ik({"heave": bad})
            with self.assertRaises(ValueError):
                kin.compute_fk([1025.0] * 5 + [bad])
        with self.assertRaises(ValueError):
            kin.compute_fk([1025.0] * 5)


class TestForwardKinematics(unittest.TestCase):
    def assert_round_trip(self, pose: dict[str, float], warm: dict[str, float] | None = None) -> dict[str, Any]:
        ik = kin.compute_ik(pose)
        fk = kin.compute_fk(ik["lengths_mm"], warm)
        self.assertTrue(fk["feasible"], pose)
        self.assertLess(fk["residual_mm"], 0.001)
        self.assertLessEqual(fk["iterations"], 6)
        self.assertLess(largest_gap(ik["plat_world"], fk["plat_world"]), POSITION_TOL_MM, pose)
        if not ik["clamped"]:
            for got, name in zip(fk["rpy"], ("roll", "pitch", "yaw"), strict=True):
                self.assertAlmostEqual(got, pose.get(name, 0.0), delta=ANGLE_TOL_DEG, msg=str(pose))
            for name in ("surge", "sway", "heave"):
                self.assertAlmostEqual(fk["pose"][name], pose.get(name, 0.0), delta=POSITION_TOL_MM, msg=str(pose))
        return fk

    def test_round_trip_over_the_pose_space(self) -> None:
        for pose in [{}, *single_dof_poses(), *random_poses(6, 600)]:
            self.assert_round_trip(pose)

    def test_warm_start_gives_the_same_answer_along_a_path(self) -> None:
        warm: dict[str, float] | None = None
        for step in range(200):
            phase = step * 0.05
            pose = {"surge": 50 * math.cos(phase), "sway": 50 * math.sin(phase), "roll": 6 * math.sin(phase), "yaw": 8 * math.sin(2 * phase)}
            warm = self.assert_round_trip(pose, warm)["pose"]

    def test_a_useless_warm_start_is_ignored(self) -> None:
        lengths = kin.compute_ik({"roll": 5.0, "heave": 30.0})["lengths_mm"]
        cold = kin.compute_fk(lengths)
        for warm in ({"heave": math.nan}, {"yaw": math.inf}, {"heave": -5000.0}, {"roll": 90.0, "surge": 400.0}):
            self.assertLess(largest_gap(kin.compute_fk(lengths, warm)["plat_world"], cold["plat_world"]), POSITION_TOL_MM)
        rng = random.Random(9)
        for pose in random_poses(10, 100):
            far_off = {k: rng.uniform(-900, 900) if k in ("sway", "surge", "heave") else rng.uniform(-180, 180) for k in pose}
            self.assert_round_trip(pose, far_off)

    def check_any_input(self, axes: Sequence[float]) -> dict[str, Any]:
        lengths = kin.axes_to_lengths(axes)
        fk = kin.compute_fk(lengths)
        assert_all_finite(self, fk)
        assert_rigid(self, fk["plat_world"])
        self.assertLessEqual(fk["iterations"], 15)
        self.assertGreater(sum(p[2] for p in fk["plat_world"]), 0.0, "The platform never ends up under the base")
        worst = max(abs(a - b) for a, b in zip(leg_lengths(fk["plat_world"]), lengths, strict=True))
        self.assertAlmostEqual(fk["residual_mm"], worst, delta=0.03)
        elevation = lowest_elevation_deg(fk["plat_world"])
        if min(abs(worst - kin.FK_FEASIBLE_MM), abs(elevation - kin.MIN_ELEVATION_DEG)) > 0.05:
            reachable = worst <= kin.FK_FEASIBLE_MM and elevation >= kin.MIN_ELEVATION_DEG
            self.assertEqual(fk["feasible"], reachable, (axes, worst, elevation))
        return fk

    def test_one_actuator_run_out_on_the_bench_is_infeasible(self) -> None:
        for axis in range(6):
            for out, feasible in ((61000, True), (62500, False), (65535, False)):
                axes = [0] * 6
                axes[axis] = out
                self.assertEqual(self.check_any_input(axes)["feasible"], feasible, axes)

    def test_impossible_combinations_are_flagged_alike_on_every_arm(self) -> None:
        """The rig looks the same mirrored or turned 120 degrees, so renumbering the legs may never change a verdict."""
        verdicts = {axes: self.check_any_input(axes)["feasible"] for axes in itertools.product((0, 21845, 43690, 65535), repeat=6)}
        impossible = {axes for axes, feasible in verdicts.items() if not feasible}
        self.assertGreater(len(impossible), 200)
        self.assertGreater(len(verdicts) - len(impossible), 200)
        for order in (MIRROR, THIRD_TURN):
            self.assertEqual({tuple(axes[i] for i in order) for axes in impossible}, impossible)

    def test_random_inputs_stay_finite_and_honest(self) -> None:
        rng = random.Random(8)
        for _ in range(500):
            self.check_any_input([rng.uniform(0, 65535) for _ in range(6)])

    def test_lengths_no_rig_can_have_still_give_a_finite_picture(self) -> None:
        for lengths in ([0.0] * 6, [0.0, 1e9] * 3, [100.0] * 5 + [9000.0]):
            fk = kin.compute_fk(lengths)
            assert_all_finite(self, fk)
            self.assertFalse(fk["feasible"])
            self.assertGreater(fk["residual_mm"], kin.FK_FEASIBLE_MM)
            self.assertLessEqual(fk["iterations"], 15)
        rng = random.Random(11)
        for _ in range(300):
            fk = kin.compute_fk([rng.uniform(0, 3000) for _ in range(6)])
            self.assertLessEqual(fk["iterations"], 15)
            self.assertGreater(sum(p[2] for p in fk["plat_world"]), 0.0, "The platform never ends up under the base")


class TestTravelScale(unittest.TestCase):
    def test_travel_scales_the_stroke_from_the_bottom(self) -> None:
        for travel in (20, 35, 50, 100):
            low, mid, high = kin.axes_to_lengths([0, 32767.5, 65535], travel)
            stroke = kin.FULL_STROKE_MM * travel / 100
            for got, want in ((low, 0.0), (mid, stroke / 2), (high, stroke)):
                self.assertAlmostEqual(got, kin.MIN_LENGTH_MM + want, places=6)

    def assert_picture(self, rig: server.RigController, axes: list[int]) -> None:
        snap = rig.get_snapshot()
        ik, lengths = snap["ik"], kin.axes_to_lengths(axes, snap["tuning"]["travel"])
        self.assertEqual((ik["u16"], snap["axes_u16"]), (axes, axes))
        self.assertEqual(ik["lengths_mm"], [round(v, 2) for v in lengths])
        fk = kin.compute_fk(lengths)
        self.assertLess(largest_gap(ik["plat_world"], fk["plat_world"]), POSITION_TOL_MM)
        self.assertEqual(ik["feasible"], fk["feasible"])

    def test_snapshot_shows_whichever_axes_are_active_at_the_current_travel(self) -> None:
        rig = server.RigController()
        self.addCleanup(rig.shutdown)
        rig.subscribers.append(queue.Queue(maxsize=1))
        for travel in (100, 60, 20):
            with self.subTest(travel=travel), rig.lock:  # Held, so the worker cannot slew in between
                rig.tuning["travel"] = travel
                rig.power_state, rig.axis_override, rig.proxy_running = "PARKED", False, False
                rig.pose.update(roll=4.0, heave=20.0)
                self.assert_picture(rig, kin.compute_ik({"roll": 4.0, "heave": 20.0})["u16"])
                rig.axis_override, rig.target_axes_u16 = True, [60000, 0, 1000, 0, 0, 0]
                self.assert_picture(rig, [60000, 0, 1000, 0, 0, 0])
                rig.power_state, rig.output_axes_u16 = "LIFTED", [31000.4, 32000.0, 33000.0, 34000.0, 33000.0, 32000.0]
                self.assert_picture(rig, [31000, 32000, 33000, 34000, 33000, 32000])
                rig.proxy_running, rig.proxy_preview_axes_u16 = True, [40000, 39000, 38000, 37000, 36000, 35000]
                self.assert_picture(rig, [40000, 39000, 38000, 37000, 36000, 35000])
                rig.proxy_forward = True
                self.assert_picture(rig, [31000, 32000, 33000, 34000, 33000, 32000])
                rig.proxy_forward = rig.proxy_running = False


if __name__ == "__main__":
    unittest.main(verbosity=2)
