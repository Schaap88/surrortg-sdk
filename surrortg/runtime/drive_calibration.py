"""Contract N calibration for the skid-steer firmware mixer."""

from fractions import Fraction

LEFT = "left_output_percent"
RIGHT = "right_output_percent"
CAP = "speed_cap_percent"
SPOT = "spot_turn_percent"
# Full steering at full throttle, in percent of motor command. It is also the
# spot-turn default, which leaves steering independent of throttle.
STEERING_PERCENT = 20
IDENTITY = (100, 100, 100, STEERING_PERCENT)
DRIVE_INPUTS = {"joystick_main", "drive_joystick"}


class CalibrationCalculationError(RuntimeError):
    pass


def valid_sides(left, right):
    return (
        type(left) is int and type(right) is int
        and 75 <= left <= 100 and 75 <= right <= 100
        and max(left, right) == 100
    )


def parse_calibration(block):
    if (
        not isinstance(block, dict)
        or block.keys() - {SPOT} != {"version", LEFT, RIGHT, CAP}
        or type(block["version"]) is not int or block["version"] != 1
        or not valid_sides(block[LEFT], block[RIGHT])
        or type(block[CAP]) is not int or not 30 <= block[CAP] <= 100
    ):
        raise ValueError("Invalid drive calibration")
    spot = block.get(SPOT, STEERING_PERCENT)
    if type(spot) is not int or not STEERING_PERCENT <= spot <= 100:
        raise ValueError("Invalid drive calibration")
    return block[LEFT], block[RIGHT], block[CAP], spot


def axis(value):
    if type(value) not in (int, float) or not -1 <= value <= 1:
        raise ValueError("Control value outside normalized range")
    return Fraction(str(value))


def calibrated_drive(x, y, calibration):
    """Return signed throttle and steering before encoding their byte offsets.

    Full steering goes from the spot-turn value at zero throttle to
    STEERING_PERCENT at full throttle, linearly in the throttle magnitude.
    """
    left_percent, right_percent, cap, spot = calibration
    forward = axis(y)
    throttle = forward * 100
    steering = axis(x) * (spot - (spot - STEERING_PERCENT) * abs(forward))
    left = max(-100, min(100, throttle - steering)) * Fraction(left_percent, 100)
    right = max(-100, min(100, throttle + steering)) * Fraction(right_percent, 100)
    peak = max(abs(left), abs(right))
    if peak > cap:
        scale = cap / peak
        left *= scale
        right *= scale
    left, right = int(left), int(right)
    if (left - right) % 2:
        if abs(left) > abs(right):
            left -= 1 if left > 0 else -1
        else:
            right -= 1 if right > 0 else -1
    return (left + right) // 2, (right - left) // 2
