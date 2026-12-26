"""One read-only geometry operation over a frozen project snapshot projection."""

import base64
import hashlib
import io
import json
from pathlib import Path
import sys

import cadquery as cq

# python -I excludes the working directory. Import only the packaged CAD code.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from cad_samples.review.measurement import interference_on_shape, measure_gap_on_shape
from cad_samples.snapshot import part_ids_for_shape


def query(request):
    manifest, index, task = request["manifest"], request["index"], request["query"]
    identity = manifest["identity"]
    data = base64.b64decode(request["brep"], validate=True)
    if hashlib.sha256(data).hexdigest() != identity["geometry_sha256"]:
        raise ValueError("Wrong BREP for selected version")
    shape = cq.Shape.importBrep(io.BytesIO(data))
    if not shape.isValid():
        raise ValueError("Invalid CAD shape")
    owners = {entry["element_id"]: entry["reference"]["part_id"]
              for key in ("faces", "edges") for entry in index[key]}
    if "parts" in index:
        parts = index["parts"]
        if (len(parts) < 2 or identity["part_id"] in parts
                or part_ids_for_shape(shape, parts) != owners):
            raise ValueError("CAD topology does not match selected parts")
    elif len(shape.Solids()) != 1 or set(owners.values()) != {identity["part_id"]}:
        raise ValueError("Invalid single part selection")
    if task["operation"] == "measure_gap":
        return measure_gap_on_shape(manifest, index, shape, task["references"])
    if task["operation"] == "check_interference":
        left, right = task["parts"]
        return interference_on_shape(manifest, index, shape, left, right)
    raise ValueError("Unsupported CAD query")


if __name__ == "__main__":
    line = sys.stdin.buffer.readline(16 * 1024 * 1024 + 1)
    if not line.endswith(b"\n") or len(line) > 16 * 1024 * 1024:
        raise SystemExit(1)
    result = json.dumps(query(json.loads(line)), allow_nan=False, separators=(",", ":")).encode()
    if len(result) > 4 * 1024 * 1024:
        raise SystemExit(1)
    sys.stdout.buffer.write(result)
