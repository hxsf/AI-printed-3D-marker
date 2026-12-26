"""One native counterpart of the public R1 fixture, with only Left.Height editable."""

from copy import deepcopy
import math
from pathlib import Path

from ..freecad_pcb.archive import (EPS, R1_PARTS, fingerprint, finish_snapshot, frozen,
                                  geometry_index, prepare_snapshot)
from ..generate import compare_parts, empty_directory
from ..snapshot import digest

DRIVER = "Left.Height"


def left_top(shape, index, height):
    matches = [row["reference"] for row, face in zip(index["faces"], shape.Faces(), strict=True)
               if row["reference"]["part_id"] == "left" and face.geomType() == "PLANE"
               and math.dist(face.Center().toTuple(), [9, 12, 3 + height]) < EPS
               and abs(face.Area() - 64) < EPS and face.normalAt().z > 1 - EPS]
    if len(matches) != 1:
        raise ValueError("Expected a single left top face")
    return matches[0]


def write_r1(root, height, *, parent=None, mark=None, expected_old_mm=None):
    old = mark["source_version"] if parent else None
    snapshot = root / "snapshot"
    shape, params, source_hash, kernel = prepare_snapshot(root, height, parent, old, expected_old_mm, r1=True)
    proof = {"parent": old, "mark": mark, "driver": DRIVER, "expected_old_mm": expected_old_mm,
             "left_height_mm": height, "left_top_mm": shape.Solids()[1].BoundingBox().zmax}
    geometry = digest(snapshot / "model.brep")
    seed = [geometry, digest(snapshot / "model.FCStd"), source_hash, kernel, proof]
    identity = {"model_uid": "public-review-fixture-r1", "part_id": "fixture-assembly",
                "version": "r1-native-v2" if parent else "r1-native-v1", "geometry_sha256": geometry,
                "preview_id": "preview-" + fingerprint(seed)}
    index = geometry_index(shape, snapshot, identity, parts=R1_PARTS)
    proof["left_top_reference"] = left_top(shape, index, height)
    if parent:
        _, _, before = frozen(parent, old)
        pairs = zip(R1_PARTS, before.Solids(), shape.Solids(), strict=True)
        diff = compare_parts(pairs, old["identity"], identity, snapshot / "diff")
        if [item["part_id"] for item in diff["changes"]] != ["left"]:
            raise ValueError("Unexpected R1 part changes")
        regions = diff["changes"][0]["regions"]
        if regions["removed"] or abs(regions["added"]["volume_mm3"] - 64 * (height - expected_old_mm)) > EPS:
            raise ValueError("Unexpected R1 material change")
        proof["added_mm3"] = regions["added"]["volume_mm3"]
    return finish_snapshot(root, identity, shape, params, source_hash, kernel, proof, r1=True)


class R1Tools:
    """Create only the local FreeCAD fixture. Do not import a path supplied in a request."""

    def __init__(self, root):
        self._root = Path(root).resolve()
        empty_directory(self._root)
        self._base = self._root / "base" / "snapshot"
        self._version, _ = write_r1(self._base.parent, 10)

    def inspect(self):
        manifest, index, shape = frozen(self._base, self._version)
        ref = left_top(shape, index, manifest["parameters"]["left_height_mm"])
        return {"source_version": deepcopy(self._version), "reference": ref}
