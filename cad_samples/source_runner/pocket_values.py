"""Fixed integer dimensions shared with the isolated FreeCAD worker."""

from hashlib import sha256
import json


def valid_dims(dims):
    if type(dims) is not list or len(dims) != 8 or any(type(v) is not int for v in dims):
        return False
    length, width, t, x, y, dx, dy, d = dims
    return (1000 <= length <= 20000 and 1000 <= width <= 20000 and 300 <= t <= 5000
            and min(x, y, dx, dy, length - x - dx, width - y - dy) >= 100 and 10 <= d < t - 100)


def valid_binding(value):
    """Only the centered recipe frozen by the API can enter this producer."""
    if type(value) is not dict or not valid_dims(value.get("dims100")):
        return False
    dims = value["dims100"]
    length, width, _, x, y, dx, dy, _ = dims
    # Preserve the API's compact specification and the archive's spaced chain.
    spec = json.dumps(["rect-pocket-create-v1", dims], separators=(",", ":")).encode("ascii")
    return (2 * x + dx == length and 2 * y + dy == width and value == {
        "kind": "rect-pocket-v1", "dims100": dims, "input_sha256": sha256(spec).hexdigest(),
        "chain_sha256": sha256(b'["Body", "Stock", "Sketch", "Pocket"]').hexdigest(),
    })


def units100(value):
    if type(value) not in (int, float) or not 0 <= value <= 50 or round(value, 2) != value:
        raise ValueError("Expected an exact hundredth of a millimetre")
    return round(value * 100)
