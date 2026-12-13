import hashlib
import json
import unittest
from fractions import Fraction
from pathlib import Path

from surrortg.runtime import TcpRobotBackend
from surrortg.runtime.drive_calibration import IDENTITY, calibrated_drive, parse_calibration


def firmware_mix(throttle, steering):
    return tuple(max(-100, min(100, side)) for side in (
        throttle - steering, throttle + steering,
    ))


class RecordingEndpoint:
    def __init__(self):
        self.sent = []

    async def send(self, data):
        self.sent.append(data)


async def backend_sides(x, y, values):
    """The firmware sides for the frames the physical backend really writes."""
    backend = TcpRobotBackend("417", 1)
    backend._running, backend._status.ready = True, True
    backend._endpoint = endpoint = RecordingEndpoint()
    backend.drive_calibration = values
    assert await backend.apply_control({"id": "joystick_main", "command": {"x": x, "y": y}})
    frames = endpoint.sent[0]
    assert (frames[0], frames[2], len(frames)) == (3, 1, 4)
    return firmware_mix(frames[3] - 100, frames[1] - 100)


class DriveCalibrationTest(unittest.TestCase):
    def test_shared_fixture(self):
        path = Path(__file__).with_name("runtime-config-calibration-v1.json")
        fixture = json.loads(path.read_text())
        canonical = json.dumps(fixture["projection"], sort_keys=True, separators=(",", ":"))
        self.assertEqual(canonical, fixture["canonical_json"])
        self.assertEqual("sha256:" + hashlib.sha256(canonical.encode()).hexdigest(), fixture["digest"])
        self.assertEqual(parse_calibration(fixture["projection"]["robots"][0]["runtime_config"]["drive_calibration"]),
                         (96, 100, 80, 20))

    def test_calibrated_grid_and_intermediate_frame(self):
        cases = {
            (75, 100, 30): 48,
            (100, 75, 30): 48,
            (75, 100, 100): 100,
            (100, 75, 100): 100,
            (96, 100, 80): 100,
        }
        for calibration, expected_peak in cases.items():
            left_percent, right_percent, cap = calibration
            calibration = (*calibration, 20)
            min_t, max_t, min_s, max_s = 0, 0, 0, 0
            self.assertEqual(calibrated_drive(0, 0, calibration), (0, 0))
            for y in range(-100, 101):
                for x in range(-100, 101):
                    throttle, steering = calibrated_drive(x / 100, y / 100, calibration)
                    left, right = firmware_mix(y, Fraction(x, 5))
                    targets = (left * Fraction(left_percent, 100), right * Fraction(right_percent, 100))
                    scale = Fraction(cap, max(cap, *map(abs, targets)))
                    for actual, target in zip(firmware_mix(throttle, steering), targets):
                        target *= scale
                        self.assertLessEqual(abs(actual), abs(target))
                        self.assertGreaterEqual(actual * target, 0)
                        self.assertLess(abs(target) - abs(actual), 2)
                        self.assertLessEqual(abs(actual), cap)
                    min_t, max_t = min(min_t, throttle), max(max_t, throttle)
                    min_s, max_s = min(min_s, steering), max(max_s, steering)
            # Old throttle and new steering are independent during the first frame.
            peak = max(abs(side) for t in (min_t, max_t) for s in (min_s, max_s)
                       for side in firmware_mix(t, s))
            self.assertEqual(peak, expected_peak, calibration)

    def test_spot_turn_block_is_optional_and_bounded(self):
        block = dict(version=1, left_output_percent=100, right_output_percent=100, speed_cap_percent=100)
        self.assertEqual(parse_calibration(block), IDENTITY)
        for value in (20, 21, 100):
            self.assertEqual(parse_calibration({**block, "spot_turn_percent": value}), (100, 100, 100, value))
        for value in (19, 101, 50.0, "50", True, None):
            with self.assertRaises(ValueError):
                parse_calibration({**block, "spot_turn_percent": value})

    def test_spot_turn_applies_at_zero_throttle_and_fades_to_full_throttle(self):
        for spot in (20, 40, 100):
            values = (100, 100, 100, spot)
            self.assertEqual(calibrated_drive(0, 0, values), (0, 0))
            self.assertEqual(calibrated_drive(1, 0, values), (0, spot))
            self.assertEqual(calibrated_drive(-1, 0, values), (0, -spot))
            # Full throttle keeps the default steering, forwards and backwards.
            self.assertEqual(calibrated_drive(1, 1, values), calibrated_drive(1, 1, IDENTITY))
            self.assertEqual(calibrated_drive(-1, -1, values), calibrated_drive(-1, -1, IDENTITY))
        # Half throttle: steering is halfway from the spot value to 20, and the
        # outer side clamps at full output as it already does at full stick.
        self.assertEqual(firmware_mix(*calibrated_drive(1, 0.5, (100, 100, 100, 40))), (20, 80))
        self.assertEqual(firmware_mix(*calibrated_drive(1, 0.5, (100, 100, 100, 100))), (-10, 100))

    def test_spot_turn_is_symmetric_monotonic_capped_and_balanced(self):
        for spot in (20, 60, 100):
            for x in range(-100, 101, 5):
                previous = (-101, -101)
                for y in range(-100, 101):
                    values = (100, 100, 100, spot)
                    sides = firmware_mix(*calibrated_drive(x / 100, y / 100, values))
                    mirrored = firmware_mix(*calibrated_drive(-x / 100, y / 100, values))
                    self.assertEqual(sides, mirrored[::-1])
                    # More throttle never slows a side (within truncation's one point).
                    for side, last in zip(sides, previous):
                        self.assertGreaterEqual(side, last - 1)
                    previous = sides
                    capped = firmware_mix(*calibrated_drive(x / 100, y / 100, (75, 100, 30, spot)))
                    self.assertLessEqual(max(map(abs, capped)), 30)
                    # The weakened side stays at 75 % of its target (both are truncated integers).
                    self.assertLess(abs(capped[0]), (abs(sides[0]) + 1) * Fraction(75, 100) + 1)

    def test_spot_turn_transient_peak_and_steady_cap(self):
        """Accepted limitation (Contract N section 11): steering and throttle are
        separate frames, so new steering can meet old throttle for one update and
        pass the cap. Steady input never does.
        """
        peaks = {(30, 20): 50, (30, 100): 60, (50, 20): 70, (50, 40): 90,
                 (50, 60): 100, (60, 100): 100, (80, 20): 100}
        for (cap, spot), expected in peaks.items():
            values = (100, 100, cap, spot)
            frames = [calibrated_drive(x / 100, y / 100, values)
                      for y in range(-100, 101) for x in range(-100, 101)]
            steady = max(abs(side) for frame in frames for side in firmware_mix(*frame))
            self.assertEqual(steady, cap, values)
            throttles, steerings = zip(*frames)
            peak = max(abs(side) for t in (min(throttles), max(throttles))
                       for s in (min(steerings), max(steerings)) for side in firmware_mix(t, s))
            self.assertEqual(peak, expected, values)


class PhysicalDriveMixTest(unittest.IsolatedAsyncioTestCase):
    async def test_default_spot_turn_keeps_todays_frames(self):
        for y in range(-100, 101, 7):
            for x in range(-100, 101):
                expected = firmware_mix(round(100 + y / 100 * 100) - 100, round(100 + x / 100 * 0.2 * 100) - 100)
                self.assertEqual(await backend_sides(x / 100, y / 100, IDENTITY), expected)

    async def test_shared_practice_mix_fixture(self):
        fixture = json.loads(Path(__file__).with_name("drive-mix-v1.json").read_text())
        for case in fixture["cases"]:
            x, y, *values, left, right = case
            self.assertEqual(await backend_sides(x, y, tuple(values)), (left, right), case)
