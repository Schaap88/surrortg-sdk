import hashlib
import json
import unittest
from fractions import Fraction
from pathlib import Path

from surrortg.runtime.drive_calibration import calibrated_drive, parse_calibration


def firmware_mix(throttle, steering):
    return tuple(max(-100, min(100, side)) for side in (
        throttle - steering, throttle + steering,
    ))


class DriveCalibrationTest(unittest.TestCase):
    def test_shared_fixture(self):
        path = Path(__file__).with_name("runtime-config-calibration-v1.json")
        fixture = json.loads(path.read_text())
        canonical = json.dumps(fixture["projection"], sort_keys=True, separators=(",", ":"))
        self.assertEqual(canonical, fixture["canonical_json"])
        self.assertEqual("sha256:" + hashlib.sha256(canonical.encode()).hexdigest(), fixture["digest"])
        self.assertEqual(parse_calibration(fixture["projection"]["robots"][0]["runtime_config"]["drive_calibration"]),
                         (96, 100, 80))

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
