"""Fixed integer dimensions shared with the isolated FreeCAD worker."""

import re


def valid_dims(dims):
    if type(dims) is not list or len(dims) != 8 or any(type(v) is not int for v in dims):
        return False
    length, width, t, x, y, dx, dy, d = dims
    return (1000 <= length <= 20000 and 1000 <= width <= 20000 and 300 <= t <= 5000
            and min(x, y, dx, dy, length - x - dx, width - y - dy) >= 100 and 10 <= d < t - 100)


def valid_binding(value):
    return (type(value) is dict and set(value) == {"kind", "input_sha256", "chain_sha256", "dims100"}
            and value["kind"] == "rect-pocket-v1" and valid_dims(value["dims100"])
            and all(type(value[k]) is str and re.fullmatch("[0-9a-f]{64}", value[k])
                    for k in ("input_sha256", "chain_sha256")))


def units100(value):
    if type(value) not in (int, float) or not 0 <= value <= 50 or round(value, 2) != value:
        raise ValueError("Expected an exact hundredth of a millimetre")
    return round(value * 100)
